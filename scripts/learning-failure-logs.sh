#!/usr/bin/env bash
# Only export the fixed numeric and categorical fields of the runtime log templates.
set -euo pipefail
{
  docker logs --timestamps --since 168h --tail 200000 mem-orchestrator 2>&1 |
    awk '
      /\[intelligence\] output_limit stage=/ || /\[llm_helpers\] stream_rejected status=/ || /\[llm_helpers\] length_retry operation=/ {
        line = ($1 ~ /^[0-9T:Z.+-]+$/ ? $1 : "")
        for (i=1; i<=NF; i++) {
          if ($i ~ /^(initial|expanded|width|attempt|elapsed_s|output_budget|visible_chars|reasoning_chars|prompt_tokens|completion_tokens|reasoning_tokens|status|messages|requested_tokens|output_limit|input_limit|context_limit)=([0-9.]+|None)$/ ||
              $i ~ /^(operation|outcome|stage|next|code|effort|reason|structured)=(open_work_completion|attendance_review|work_review|saved_wait_review|dependency_stake|direct_owner_request|document_resolution|claim_relevance|knowledge_summary|completion_review|conversation_completion_review|scheduled_intelligence|other|stop|length|rejected|extraction|reconciliation|split|fail|compact_retry|invalid_request|output_exhausted|output_degenerate|context_length_exceeded|output_limit_exceeded|unsupported_response_format|low|medium|high|none|True|False)$/)
            line = line " " $i
        }
        print line
        n++
      }
      END {print "matching_entries=" n+0}'
} && echo finished
