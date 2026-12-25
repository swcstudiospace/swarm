#!/usr/bin/env bun
/** Pass-through to scripts/fe_a11y_check.py: the a11y rules run in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("fe_a11y_check"));
