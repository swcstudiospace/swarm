#!/usr/bin/env bun
/** Pass-through to scripts/swarm_selfhost.py — the multi-step self-hosting harness lives in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("swarm_selfhost"));
