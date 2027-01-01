//! The Continuum kernel: repetition without loop statements.
//!
//! [`unfold`] and [`fold_until`] repeat a synchronous step and [`drive`] an
//! asynchronous one.
//! [`try_unfold`] and [`try_each`] repeat synchronous steps that can fail or
//! break, and [`try_drive`] and [`try_fold_async`] asynchronous ones. All run
//! in constant stack and allocate nothing.

use std::{
    future::Future,
    iter,
    ops::ControlFlow,
    pin::Pin,
    task::{Context, Poll},
};

use pin_project_lite::pin_project;

/// Calls `step` until it returns `Some`, and returns that value.
#[inline]
pub fn unfold<R>(step: impl FnMut() -> Option<R>) -> R {
    match iter::repeat_with(step).find_map(std::convert::identity) {
        Some(value) => value,
        None => unreachable!("an endless iterator only stops on a value"),
    }
}

/// Threads an owned `state` through `step` until it breaks, and returns the
/// break value. For state that each step consumes, such as a lock guard.
#[inline]
pub fn fold_until<S, R>(state: S, mut step: impl FnMut(S) -> ControlFlow<R, S>) -> R {
    let mut state = Some(state);
    unfold(
        move || match step(state.take().expect("every step hands the state back")) {
            ControlFlow::Continue(next) => {
                state = Some(next);
                None
            }
            ControlFlow::Break(value) => Some(value),
        },
    )
}

/// Threads `state` through `step` until it breaks, and returns the break value.
///
/// Steps that are immediately ready run within one poll; a pending step yields
/// to the executor.
pub async fn drive<S, R, F, Fut>(state: S, step: F) -> R
where
    F: FnMut(S) -> Fut,
    Fut: Future<Output = ControlFlow<R, S>>,
{
    Drive {
        step,
        state: Some(state),
        pending: None,
    }
    .await
}

/// What one step of a repetition answers: a [`ControlFlow`], alone or inside
/// the `Result` or `Option` that `?` propagates.
pub trait Step: Sized {
    /// The outcome of the whole repetition.
    type Done;

    /// The answer that asks for another step.
    fn next() -> Self;

    /// `None` asks for another step; `Some` is the outcome.
    fn done(self) -> Option<Self::Done>;

    /// The answer that carries `done`.
    fn stop(done: Self::Done) -> Self;
}

impl<B> Step for ControlFlow<B> {
    type Done = B;

    #[inline]
    fn next() -> Self {
        Self::Continue(())
    }

    #[inline]
    fn done(self) -> Option<B> {
        match self {
            Self::Continue(()) => None,
            Self::Break(value) => Some(value),
        }
    }

    #[inline]
    fn stop(done: B) -> Self {
        Self::Break(done)
    }
}

impl<B, E> Step for Result<ControlFlow<B>, E> {
    type Done = Result<B, E>;

    #[inline]
    fn next() -> Self {
        Ok(ControlFlow::Continue(()))
    }

    #[inline]
    fn done(self) -> Option<Result<B, E>> {
        match self {
            Ok(ControlFlow::Continue(())) => None,
            Ok(ControlFlow::Break(value)) => Some(Ok(value)),
            Err(error) => Some(Err(error)),
        }
    }

    #[inline]
    fn stop(done: Result<B, E>) -> Self {
        done.map(ControlFlow::Break)
    }
}

impl<B> Step for Option<ControlFlow<B>> {
    type Done = Option<B>;

    #[inline]
    fn next() -> Self {
        Some(ControlFlow::Continue(()))
    }

    #[inline]
    fn done(self) -> Option<Option<B>> {
        match self {
            Some(ControlFlow::Continue(())) => None,
            Some(ControlFlow::Break(value)) => Some(Some(value)),
            None => Some(None),
        }
    }

    #[inline]
    fn stop(done: Option<B>) -> Self {
        done.map(ControlFlow::Break)
    }
}

/// [`unfold`] for steps that can fail or break: calls `step` until it stops.
#[inline]
pub fn try_unfold<S: Step>(mut step: impl FnMut() -> S) -> S::Done {
    unfold(move || step().done())
}

/// Hands each item to `step` until one stops, and returns that answer, or
/// [`Step::next`] once the items run out.
#[inline]
pub fn try_each<I: IntoIterator, S: Step>(items: I, mut step: impl FnMut(I::Item) -> S) -> S {
    items
        .into_iter()
        .find_map(move |item| step(item).done())
        .map_or_else(S::next, S::stop)
}

/// [`drive`] for steps that can fail: the first error ends the repetition.
///
/// Like [`drive`], it takes a plain closure returning a future rather than an
/// async closure, so the whole future stays `Send` when its parts are: thread
/// what a step borrows mutably through `state`.
pub async fn try_drive<S, R, E, F, Fut>(state: S, mut step: F) -> Result<R, E>
where
    F: FnMut(S) -> Fut,
    Fut: Future<Output = Result<ControlFlow<R, S>, E>>,
{
    drive(state, |state| {
        let running = step(state);
        async move {
            match running.await {
                Ok(ControlFlow::Continue(state)) => ControlFlow::Continue(state),
                Ok(ControlFlow::Break(value)) => ControlFlow::Break(Ok(value)),
                Err(error) => ControlFlow::Break(Err(error)),
            }
        }
    })
    .await
}

/// Awaits `step` for each item in turn, threading `state` through, until one
/// breaks or fails. Once the items run out the answer is the final state.
pub async fn try_fold_async<I, S, B, E, F, Fut>(
    items: I,
    state: S,
    mut step: F,
) -> Result<ControlFlow<B, S>, E>
where
    I: IntoIterator,
    F: FnMut(S, I::Item) -> Fut,
    Fut: Future<Output = Result<ControlFlow<B, S>, E>>,
{
    let mut items = items.into_iter();
    drive(state, |state| {
        let running = match items.next() {
            Some(item) => Ok(step(state, item)),
            None => Err(state),
        };
        async move {
            let running = match running {
                Ok(running) => running,
                Err(state) => return ControlFlow::Break(Ok(ControlFlow::Continue(state))),
            };
            match running.await {
                Ok(ControlFlow::Continue(state)) => ControlFlow::Continue(state),
                Ok(ControlFlow::Break(value)) => ControlFlow::Break(Ok(ControlFlow::Break(value))),
                Err(error) => ControlFlow::Break(Err(error)),
            }
        }
    })
    .await
}

pin_project! {
    struct Drive<S, F, Fut> {
        step: F,
        // Present between steps; a running step owns it.
        state: Option<S>,
        #[pin]
        pending: Option<Fut>,
    }
}

impl<S, R, F, Fut> Future for Drive<S, F, Fut>
where
    F: FnMut(S) -> Fut,
    Fut: Future<Output = ControlFlow<R, S>>,
{
    type Output = R;

    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<R> {
        let mut this = self.project();
        unfold(move || {
            if this.pending.is_none() {
                let state = this.state.take().expect("`drive` polled after completion");
                this.pending.set(Some((this.step)(state)));
            }
            let running = this
                .pending
                .as_mut()
                .as_pin_mut()
                .expect("a step was just started");
            let Poll::Ready(flow) = running.poll(cx) else {
                return Some(Poll::Pending);
            };
            this.pending.set(None);
            match flow {
                ControlFlow::Continue(state) => {
                    *this.state = Some(state);
                    None
                }
                ControlFlow::Break(value) => Some(Poll::Ready(value)),
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use std::{
        future::{poll_fn, ready},
        pin::pin,
        task::Waker,
    };

    use super::*;

    /// Polls `future` to completion, returning it with the number of polls.
    fn block_on<T>(future: impl Future<Output = T>) -> (T, usize) {
        let mut future = pin!(future);
        let mut cx = Context::from_waker(Waker::noop());
        let mut polls = 0;
        unfold(|| {
            polls += 1;
            match future.as_mut().poll(&mut cx) {
                Poll::Ready(value) => Some((value, polls)),
                Poll::Pending => None,
            }
        })
    }

    #[test]
    fn unfold_runs_three_million_steps() {
        let mut count = 0_u32;
        let doubled = unfold(|| {
            count += 1;
            (count == 3_000_000).then_some(u64::from(count) * 2)
        });
        assert_eq!(doubled, 6_000_000);
    }

    #[test]
    fn drive_runs_ready_steps_within_one_poll() {
        let outcome = block_on(drive(0_u32, |n| {
            ready(if n == 200_000 {
                ControlFlow::Break(n)
            } else {
                ControlFlow::Continue(n + 1)
            })
        }));
        assert_eq!(outcome, (200_000, 1));
    }

    #[test]
    fn drive_yields_while_a_step_is_pending() {
        let outcome = block_on(drive(0_u32, |n| {
            let mut yielded = false;
            poll_fn(move |cx| {
                if !std::mem::replace(&mut yielded, true) {
                    cx.waker().wake_by_ref();
                    return Poll::Pending;
                }
                Poll::Ready(if n == 3 {
                    ControlFlow::Break(n)
                } else {
                    ControlFlow::Continue(n + 1)
                })
            })
        }));
        assert_eq!(outcome, (3, 5));
    }

    #[test]
    fn try_unfold_stops_on_break_and_on_error() {
        let mut count = 0;
        let broke: Result<u32, &str> = try_unfold(|| {
            count += 1;
            Ok(if count == 3 {
                ControlFlow::Break(count)
            } else {
                ControlFlow::Continue(())
            })
        });
        assert_eq!(broke, Ok(3));
        let failed: Result<ControlFlow<u32>, &str> = try_each([1, 2, 3], |n| {
            if n == 2 {
                Err("two")
            } else {
                Ok(ControlFlow::Continue(()))
            }
        });
        assert_eq!(failed, Err("two"));
    }

    #[test]
    fn try_fold_async_threads_state_and_stops_on_break() {
        let mut seen = Vec::new();
        let (flow, _) = block_on(try_fold_async(1.., &mut seen, |seen, n| async move {
            seen.push(n);
            Ok::<_, ()>(if n == 3 {
                ControlFlow::Break(n * 2)
            } else {
                ControlFlow::Continue(seen)
            })
        }));
        assert_eq!(
            flow.map(|flow| match flow {
                ControlFlow::Break(value) => Some(value),
                ControlFlow::Continue(_) => None,
            }),
            Ok(Some(6))
        );
        assert_eq!(seen, [1, 2, 3]);
    }
}
