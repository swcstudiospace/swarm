//! Canonical simple-graph topology contract shared by the scheduler core and its bindings.
//!
//! This is the single authority for validating a flat `(nodes, edges)` graph and producing its
//! deterministic ordering. Host bindings (`crates/gsd-python` / `swarm._native`) delegate here
//! rather than maintaining a second implementation.

use std::collections::{HashMap, HashSet};
use std::ops::ControlFlow;

/// A refusal from [`simple_topological_order`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SimpleGraphError {
    /// Two nodes share an id.
    DuplicateNode(String),
    /// An edge references a node absent from the node list.
    UnknownNode(String),
    /// The dependency graph contains a cycle.
    Cycle,
}

impl std::fmt::Display for SimpleGraphError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::DuplicateNode(node) => write!(f, "duplicate node {node:?}"),
            Self::UnknownNode(node) => write!(f, "edge references unknown node {node:?}"),
            Self::Cycle => write!(f, "dependency cycle"),
        }
    }
}

impl std::error::Error for SimpleGraphError {}

/// Validate a flat node/edge graph and return a deterministic topological order.
///
/// Duplicate node ids and unknown edge endpoints are refused first, then cycles. With
/// `legacy_fallback` true the validated insertion order is returned (legacy callers); with false
/// the canonical Kahn order is returned, breaking ready-node ties by insertion index.
pub fn simple_topological_order(
    nodes: &[String],
    edges: &[(String, String)],
    legacy_fallback: bool,
) -> Result<Vec<String>, SimpleGraphError> {
    let mut seen: HashSet<&str> = HashSet::with_capacity(nodes.len());
    if let Some(node) = nodes.iter().find(|node| !seen.insert(node.as_str())) {
        return Err(SimpleGraphError::DuplicateNode(node.clone()));
    }
    if let Some(endpoint) = edges
        .iter()
        .flat_map(|(from, to)| [from, to])
        .find(|endpoint| !seen.contains(endpoint.as_str()))
    {
        return Err(SimpleGraphError::UnknownNode(endpoint.clone()));
    }
    let index: HashMap<&str, usize> = nodes
        .iter()
        .enumerate()
        .map(|(i, node)| (node.as_str(), i))
        .collect();
    let mut indegree: HashMap<&str, usize> = nodes.iter().map(|n| (n.as_str(), 0)).collect();
    let mut outgoing: HashMap<&str, Vec<&str>> = HashMap::new();
    edges.iter().try_for_each(|(from, to)| {
        outgoing.entry(from.as_str()).or_default().push(to.as_str());
        let degree = indegree
            .get_mut(to.as_str())
            .ok_or_else(|| SimpleGraphError::UnknownNode(to.clone()))?;
        *degree += 1;
        Ok::<_, SimpleGraphError>(())
    })?;
    let mut ready: Vec<&str> = nodes
        .iter()
        .map(String::as_str)
        .filter(|node| indegree[node] == 0)
        .collect();
    let mut order: Vec<String> = Vec::with_capacity(nodes.len());
    // A worklist: emitting a node can make its successors ready.
    gsd_continuum::try_unfold(|| -> Result<ControlFlow<()>, SimpleGraphError> {
        let Some(pos) = ready
            .iter()
            .enumerate()
            .min_by_key(|(_, n)| index[*n])
            .map(|(i, _)| i)
        else {
            return Ok(ControlFlow::Break(()));
        };
        let node = ready.remove(pos);
        order.push(node.to_owned());
        outgoing
            .get(node)
            .into_iter()
            .flatten()
            .try_for_each(|&next| {
                let degree = indegree
                    .get_mut(next)
                    .ok_or_else(|| SimpleGraphError::UnknownNode(next.to_owned()))?;
                *degree -= 1;
                if *degree == 0 {
                    ready.push(next);
                }
                Ok::<_, SimpleGraphError>(())
            })?;
        Ok(ControlFlow::Continue(()))
    })?;
    if order.len() != nodes.len() {
        return Err(SimpleGraphError::Cycle);
    }
    Ok(if legacy_fallback {
        nodes.to_vec()
    } else {
        order
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nodes(values: &[&str]) -> Vec<String> {
        values.iter().map(|value| (*value).to_owned()).collect()
    }

    fn edges(values: &[(&str, &str)]) -> Vec<(String, String)> {
        values
            .iter()
            .map(|(from, to)| ((*from).to_owned(), (*to).to_owned()))
            .collect()
    }

    #[test]
    fn orders_valid_graph_and_refuses_invalid_ones() {
        let ids = nodes(&["c", "a", "b"]);
        let links = edges(&[("a", "b"), ("b", "c")]);
        assert_eq!(
            simple_topological_order(&ids, &links, true),
            Ok(nodes(&["c", "a", "b"]))
        );
        assert_eq!(
            simple_topological_order(&ids, &links, false),
            Ok(nodes(&["a", "b", "c"]))
        );
        assert_eq!(
            simple_topological_order(&nodes(&["a", "a"]), &[], false),
            Err(SimpleGraphError::DuplicateNode("a".to_owned()))
        );
        assert_eq!(
            simple_topological_order(&nodes(&["a"]), &edges(&[("a", "b")]), false),
            Err(SimpleGraphError::UnknownNode("b".to_owned()))
        );
        assert_eq!(
            simple_topological_order(
                &nodes(&["a", "b"]),
                &edges(&[("a", "b"), ("b", "a")]),
                false
            ),
            Err(SimpleGraphError::Cycle)
        );
    }
}
