#!/usr/bin/env bash
# 普段使いの Chrome（既定のプロファイル）を開く。
# -n が無いと、spider 用の Chrome が起動しているときにそちらが前に出るだけになる。
set -euo pipefail

open -na "Google Chrome"
