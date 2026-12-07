#!/usr/bin/env bun
/** Pass-through to scripts/check_engine_binary.py — binary presence checks stay in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("check_engine_binary"));
