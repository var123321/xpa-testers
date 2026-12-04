# shellcheck shell=bash
# Sourced by scripts/*/run_agent.sh. When the llm_base_url input is set, Claude
# Code talks to that Anthropic-compatible API (OpenRouter, DeepSeek, Kimi, GLM,
# MiniMax, Qwen...) with the LLM_API_KEY secret instead of Claude, and MODEL is
# the provider's model name. Nothing changes when LLM_BASE_URL is empty.
# A leading openai: marks an OpenAI-compatible API instead (GitHub Models, Gemini,
# Groq...): Claude Code cannot speak to those, so scripts/start_llm_bridge.sh has
# started scripts/llm_bridge.py on the runner and the agent talks to that bridge
# with the per-run LLM_PROXY_MASTER token; the provider key never leaves it.
# Results depend on how well that model reads screenshots and reasons:
# see docs/cheaper-models.md.
# Spend less with any model (docs/cheaper-models.md, "Where the money goes"):
# - an agent's turns come seconds apart, so the 5-minute prompt cache is enough;
#   the 1-hour one costs 2x the input price to write, the 5-minute one 1.25x
# - each request carries only the built-in tools the agents may use (AGENT_TOOLS),
#   not the dozen others Claude Code would describe on every turn
export FORCE_PROMPT_CACHING_5M="${FORCE_PROMPT_CACHING_5M:-1}"
AGENT_TOOLS="${AGENT_TOOLS:-Bash,Read,Write,Edit}"
if [ -n "${LLM_BASE_URL:-}" ]; then
  bridge=0
  case "${LLM_BASE_URL}" in
    openai:*)
      bridge=1
      upstream="${LLM_BASE_URL#openai:}"
      LLM_BASE_URL="http://127.0.0.1:${BRIDGE_PORT:-4000}" ;;
  esac
  if [ "$bridge" = 1 ] && [ -z "${LLM_PROXY_MASTER:-}" ]; then
    echo "llm_base_url is set to ${upstream}, but the model bridge is not running: the workflow needs its Model bridge step" >&2
    return 1
  fi
  if [ -z "${LLM_API_KEY:-}" ] && [ -z "${LLM_PROXY_MASTER:-}" ]; then
    echo "llm_base_url is set, but the LLM_API_KEY secret is empty" >&2
    return 1
  fi
  case "${MODEL:-}" in
    "" | sonnet | opus | haiku | default)
      echo "llm_base_url is set: put the provider's model name in the model input, not '${MODEL:-}'" >&2
      return 1 ;;
  esac
  export ANTHROPIC_BASE_URL="${LLM_BASE_URL%/}"
  export ANTHROPIC_AUTH_TOKEN="${LLM_PROXY_MASTER:-$LLM_API_KEY}" ANTHROPIC_API_KEY=""
  unset CLAUDE_CODE_OAUTH_TOKEN
  # Claude Code also sends small background requests (titles, summaries) to its
  # "haiku" slot: the provider only knows MODEL, so every slot uses it
  for v in ANTHROPIC_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL \
           ANTHROPIC_DEFAULT_HAIKU_MODEL CLAUDE_CODE_SUBAGENT_MODEL; do
    export "$v=$MODEL"
  done
  export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 API_TIMEOUT_MS="${API_TIMEOUT_MS:-600000}"
  if [ "$bridge" = 1 ]; then
    echo "Model $MODEL through the bridge to ${upstream#*://}"
  else
    llm_host=${LLM_BASE_URL#*://}; llm_host=${llm_host%%/*}
    echo "Model $MODEL through ${llm_host##*@}"
  fi
fi
