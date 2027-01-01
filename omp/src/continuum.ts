/**
 * Iteration without loop statements: the part of the estate continuum kernel
 * (`@oh-my-pi/pi-continuum`) this extension uses, kept local so omp/ imports
 * nothing from outside itself. Stacks stay shallow: arrays are walked natively
 * and {@link unfold} adds logarithmically many frames for a long walk.
 */

/** A walk that ran out of items, so it is told apart from a value the visitor returned. */
const END: unique symbol = Symbol("continuum.end");

/** 2^49 groups of eight steps cover 2^52 steps. */
const MAX_GROUPS = 2 ** 49;

type Visit<T, R> = (item: T, index: number) => R | undefined | void;

/** Eight steps in one frame: the leaves of the walk. */
function group<R>(step: () => R | undefined | void): R | undefined | void {
	let value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	value = step();
	if (value !== undefined) return value;
	return step();
}

function span<R>(step: () => R | undefined | void, groups: number): R | undefined | void {
	if (groups === 1) return group(step);
	const half = groups / 2;
	const value = span(step, half);
	return value !== undefined ? value : span(step, half);
}

/** Runs spans that double in size, so a short walk stays shallow. */
function widen<R>(step: () => R | undefined | void, groups: number): R {
	const value = span(step, groups);
	if (value !== undefined) return value as R;
	if (groups >= MAX_GROUPS) throw new RangeError("unfold: no result after 2^52 steps");
	return widen(step, groups * 2);
}

/** Calls `step` until it returns something other than `undefined`, and returns that. */
export function unfold<R>(step: () => R | undefined | void): R {
	// The first eight steps run in this frame, so a walk that recurses adds as few frames as it can.
	let value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	if (value !== undefined) return value as R;
	value = step();
	return value !== undefined ? (value as R) : widen<R>(step, 1);
}

/**
 * A `for` loop whose body moves the index itself (flag parsers, character scanners): `step(index)` returns the next
 * index, or `undefined` to stop. Runs while the index is below `end`, and returns the index it stopped at.
 */
export function walkIndex(start: number, end: number, step: (index: number) => number | undefined): number {
	let index = start;
	let next: number | undefined;
	// short walks (a command's words) call `step` directly: no walk closure, no kernel frames
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	if (index >= end) return index;
	next = step(index);
	if (next === undefined) return index;
	index = next;
	unfold(() => {
		const following = index < end ? step(index) : undefined;
		if (following === undefined) return true;
		index = following;
	});
	return index;
}

/** A generator without its loop: iterates what `next` returns until that is `undefined`, which it must stay. */
export function iterate<T>(next: () => T | undefined): IterableIterator<T> {
	const iterator: IterableIterator<T> = {
		[Symbol.iterator]: () => iterator,
		next: () => {
			const value = next();
			return value === undefined ? { done: true, value } : { done: false, value };
		},
	};
	return iterator;
}

/** Visits what was appended to an array after its first `length` elements were walked. */
function walkAppended<T, R>(array: readonly T[], length: number, visit: Visit<T, R>): R | undefined {
	let index = length;
	const found = unfold<R | typeof END>(() => {
		if (index >= array.length) return END;
		const at = index++;
		return visit(array[at] as T, at);
	});
	return found === END ? undefined : found;
}

/** Closes an iterator after its consumer stopped early, keeping the consumer's error. */
function closeAfterThrow(iterator: Iterator<unknown>): void {
	try {
		iterator.return?.();
	} catch {
		// The visitor's error wins, as in `for…of`.
	}
}

/**
 * `for…of` with early exit: visits `items` in order until `visit` returns a value
 * other than `undefined`, and returns it. Arrays are read live, so items appended
 * during the walk are visited; other iterators are closed exactly when `for…of`
 * would close them.
 */
export function first<T, R>(items: Iterable<T>, visit: Visit<T, R>): R | undefined {
	if (Array.isArray(items)) {
		// Native `find` is inlined into the caller, as fast as `forEach`.
		const array = items as readonly T[];
		const length = array.length;
		let found: R | undefined | void;
		// Unlike `forEach` and `some`, `find` visits holes as `undefined`, as `for…of` does.
		array.find((item, index) => {
			// The array shrank: `for…of` would stop here.
			if (index >= array.length) return true;
			found = visit(item, index);
			return found !== undefined;
		});
		if (found !== undefined || array.length <= length) return found as R | undefined;
		return walkAppended(array, length, visit);
	}
	const iterator = items[Symbol.iterator]();
	let index = 0;
	const found = unfold<R | typeof END>(() => {
		const next = iterator.next();
		if (next.done) return END;
		let value: R | undefined | void;
		try {
			value = visit(next.value, index++);
		} catch (error) {
			closeAfterThrow(iterator);
			throw error;
		}
		if (value !== undefined) iterator.return?.();
		return value;
	});
	return found === END ? undefined : found;
}

/** `for…of` without early exit. */
export function each<T>(items: Iterable<T>, visit: (item: T, index: number) => void): void {
	if (Array.isArray(items)) {
		const array = items as readonly T[];
		const length = array.length;
		// `find` also visits holes, as `for…of` does.
		array.find((item, index) => {
			if (index >= array.length) return true;
			visit(item, index);
			return false;
		});
		if (array.length > length) walkAppended<T, never>(array, length, visit);
		return;
	}
	first(items, (item, index) => {
		visit(item, index);
	});
}

/**
 * Asynchronous {@link unfold}: the next step starts only after the previous one
 * settled. Constant stack and memory: no promise waits on the next iteration's.
 */
export function unfoldAsync<R>(step: () => R | undefined | void | PromiseLike<R | undefined | void>): Promise<R> {
	const { promise, resolve, reject } = Promise.withResolvers<R>();
	const advance = (): void => {
		let result: R | undefined | void | PromiseLike<R | undefined | void>;
		try {
			result = step();
		} catch (error) {
			reject(error);
			return;
		}
		Promise.resolve(result).then(value => {
			if (value === undefined) advance();
			else resolve(value as R);
		}, reject);
	};
	advance();
	return promise;
}
