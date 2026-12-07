#!/usr/bin/env bun
/** Pass-through to scripts/project_state.py — STATE projection stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("project_state"));
