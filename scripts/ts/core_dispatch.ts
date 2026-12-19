#!/usr/bin/env bun
/** Pass-through to scripts/core_dispatch.py — Task Store state stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("core_dispatch"));
