#!/usr/bin/env bun
/** Pass-through to scripts/code_checks.py: the toolchain checks run in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("code_checks"));
