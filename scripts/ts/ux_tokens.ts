#!/usr/bin/env bun
/** Pass-through to scripts/ux_tokens.py: the token and contrast checks run in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("ux_tokens"));
