#!/usr/bin/env bun
/** Pass-through to scripts/foreign_executor.py — the dispatch surface state stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("foreign_executor"));
