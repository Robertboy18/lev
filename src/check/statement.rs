//! What an axiom says, as one hash.
//!
//! The type hash of a constant names the definitions its type mentions. The
//! statement hash also covers what those definitions are, transitively, so
//! `check data = true` hashes apart when `check` or `data` changes. Proofs
//! are left out: a theorem counts with its own statement.

use std::collections::{HashMap, HashSet};

use super::hash::{Hash, Index, Node};
use super::read::{Decl, Development};

/// Statement hashes of a development, computed on demand and kept.
pub(crate) struct Statements<'a> {
    dev: &'a Development,
    index: &'a Index,
    done: HashMap<(u32, u32), Hash>,
}

impl<'a> Statements<'a> {
    pub(crate) fn new(dev: &'a Development, index: &'a Index) -> Self {
        Self {
            dev,
            index,
            done: HashMap::new(),
        }
    }

    /// The statement hash of the unit `unit` of module `module`.
    pub(crate) fn hash(&mut self, module: u32, unit: u32) -> Hash {
        let mut open = HashSet::new();
        let mut stack = vec![((module, unit), false)];
        while let Some((key, visited)) = stack.pop() {
            if self.done.contains_key(&key) || (!visited && !open.insert(key)) {
                continue;
            }
            let entry = &self.index.modules[key.0 as usize].units[key.1 as usize];
            let (own, refs) = match &self.dev.modules[key.0 as usize].units[key.1 as usize] {
                Decl::Thm(_) => (&entry.ty, &entry.type_refs),
                _ => (&entry.full, &entry.refs),
            };
            let mut children: Vec<_> = refs
                .iter()
                .map(|name| {
                    let owner = self.dev.owner_for(key.0, *name);
                    (
                        self.index.names[*name as usize],
                        owner.map(|owner| (owner.module, owner.unit)),
                    )
                })
                .collect();
            if !visited {
                stack.push((key, true));
                stack.extend(
                    children
                        .iter()
                        .filter_map(|(_, child)| *child)
                        .filter(|child| !self.done.contains_key(child))
                        .map(|child| (child, false)),
                );
                continue;
            }
            children.sort_unstable();
            let mut node = Node::new("statement");
            node.hash(own).number(children.len() as u64);
            for (name, child) in &children {
                // A reference without an owner breaks L1, and one that is
                // still open is a cycle, which no slice can contain.
                let known = child.and_then(|child| self.done.get(&child));
                node.hash(name).flag(known.is_some());
                if let Some(hash) = known {
                    node.hash(hash);
                }
            }
            self.done.insert(key, node.finish());
        }
        self.done[&(module, unit)]
    }
}
