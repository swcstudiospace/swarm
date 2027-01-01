#!/usr/bin/env bun
/** Pass-through to scripts/sec_gate.py: the scan, audits and gate state stay in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("sec_gate"));
