#!/usr/bin/env bun
/** Pass-through to scripts/swarm_soak.py — the repeated self-hosting soak and its store invariants live in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("swarm_soak"));
