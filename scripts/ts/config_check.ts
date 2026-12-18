#!/usr/bin/env bun
/** Pass-through to scripts/config_check.py — validated env config preflight stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("config_check"));
