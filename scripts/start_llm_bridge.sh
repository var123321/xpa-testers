#!/usr/bin/env bash
# Starts scripts/llm_bridge.py in the background when the llm_openai_base input is
# set, so Claude Code (which speaks Anthropic's Messages API) can talk to an
# OpenAI-compatible API instead: Gemini, Groq, GitHub Models, Mistral, Zhipu...
# and the free tiers that read screenshots.
#
# The provider key stays in UPSTREAM_KEY and never reaches the agent: the agent
# authenticates to the bridge on 127.0.0.1 with a per-run master token, and the
# bridge adds the provider key to the upstream request. GitHub Models needed only
# the runner's own token, but its host answers OK to every path now (see
# docs/cheaper-models.md), so that branch is kept for the day it returns.
#
# Exports to the following steps: LLM_BASE_URL and LLM_PROXY_MASTER.
set -euo pipefail

: "${UPSTREAM:?llm_base_url is empty}"
UPSTREAM="${UPSTREAM#openai:}"
: "${MODEL:?put the model name of the provider in the model input when llm_base_url is set}"

case "${MODEL}" in
  sonnet | opus | haiku | default)
    echo "llm_base_url is set: put the provider's model name in the model input, not '${MODEL}'" >&2
    exit 1 ;;
esac

case "${UPSTREAM}" in
  *models.github.ai*)
    # GitHub Models takes the workflow's own token, so this path needs no secret
    # at all -- and the LLM_API_KEY of another provider must never reach it.
    UPSTREAM_KEY="${GITHUB_TOKEN:-}" ;;
  *)
    UPSTREAM_KEY="${LLM_API_KEY:-}" ;;
esac
if [ -z "${UPSTREAM_KEY}" ]; then
  echo "llm_base_url is set, but both the LLM_API_KEY secret and the runner token are empty" >&2
  exit 1
fi

PORT="${BRIDGE_PORT:-4000}"
MASTER="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"

BRIDGE_UPSTREAM="${UPSTREAM}" \
BRIDGE_PATH="${BRIDGE_PATH:-$([ "${UPSTREAM}" = "https://text.pollinations.ai" ] && echo /openai || echo /chat/completions)}" \
BRIDGE_KEY="${UPSTREAM_KEY}" \
BRIDGE_MODEL="${MODEL}" \
BRIDGE_MASTER="${MASTER}" \
BRIDGE_PORT="${PORT}" \
BRIDGE_VERBOSE=1 \
BRIDGE_PROBE=1 \
  nohup python3 scripts/llm_bridge.py >bridge.log 2>&1 &

ready=0
for _ in $(seq 1 60); do
  if curl -sf -m 2 "http://127.0.0.1:${PORT}/v1/models" >/dev/null; then ready=1; break; fi
  sleep 0.5
done
if [ "${ready}" != 1 ]; then
  echo "the model bridge did not start:" >&2
  cat bridge.log >&2 || true
  exit 1
fi

{
  echo "LLM_BASE_URL=http://127.0.0.1:${PORT}"
  echo "LLM_PROXY_MASTER=${MASTER}"
} >>"$GITHUB_ENV"

# The probe's verdict belongs in the job log: when the provider rejects the key
# or the model name, this is the line that says so.
cat bridge.log || true
echo "Model ${MODEL} through the bridge to ${UPSTREAM#*://}"
