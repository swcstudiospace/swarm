#!/usr/bin/env bun
/** Pass-through to scripts/gen_state.py — STATE generation lives in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("gen_state"))
