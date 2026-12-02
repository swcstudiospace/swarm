#!/usr/bin/env bun
/** Pass-through to scripts/swarm_reaper.py — worktree probing, registry projection and the dry-run report live in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("swarm_reaper"));
