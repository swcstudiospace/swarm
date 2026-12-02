#!/usr/bin/env bun
/** Pass-through to scripts/swarm_build.py — build-output measurement and eviction live in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("swarm_build"));
