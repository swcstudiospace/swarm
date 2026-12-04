#!/usr/bin/env bun
/**
 * Pass-through to scripts/engine_shadow.py — measurements stay in Python.
 * Runs the canned dry-run report (no measurement); the real run writes the report via --out.
 */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("engine_shadow"));
