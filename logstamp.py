#!/usr/bin/env python3
"""Line-timestamper: stdin -> stdout, one line at a time, unbuffered.

Stands in for moreutils `ts` (not installed on this box). Exists so QA logs
carry a per-line wall-clock timestamp AND a running elapsed delta, which is
what makes a hung or slow QA run diagnosable after the fact.
"""
import sys
import time

start = time.time()
for line in sys.stdin:
    now = time.time()
    sys.stdout.write("[%s +%8.2fs] %s"
                     % (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
                        now - start, line))
    sys.stdout.flush()
