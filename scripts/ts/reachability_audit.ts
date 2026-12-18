#!/usr/bin/env bun
/** Pass-through to scripts/reachability_audit.py — module reachability audit stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("reachability_audit"));
