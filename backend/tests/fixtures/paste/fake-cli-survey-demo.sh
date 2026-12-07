#!/bin/bash
# fake-cli-survey-demo.sh — minimal stand-in for claude-cli, ONLY for the
# real (non-stubbed) tmux before/after proof of case 4
# (2026-09-14). Renders the same composer box as the claude-24-*.txt
# fixtures and shows, after the FIRST received Enter, the observed
# feedback survey dialog — exactly the order from the live finding with Rex.
set -u

BOX='────────────────────────────────────────────────────────────────────────────────'

render_idle() {
    clear
    printf '\n ▐▛███▜▌   Claude Code v2.1.217 (case-4 demo)\n▝▜█████▛▘  Sonnet 5 · Claude API\n  ▘▘ ▝▝    /home/agent\n\n ▎ Fake CLI — only for the tmux proof, not a real claude-cli\n\n\n\n\n\n\n\n'
    printf '%s\n' "$BOX"
    printf '❯\xc2\xa0%s\n' "$1"
    printf '%s\n' "$BOX"
    printf '  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt\n'
}

render_survey() {
    clear
    printf '\n ▐▛███▜▌   Claude Code v2.1.217 (case-4 demo)\n▝▜█████▛▘  Sonnet 5 · Claude API\n  ▘▘ ▝▝    /home/agent\n\n ▎ Fake CLI — only for the tmux proof, not a real claude-cli\n\n\n\n\n'
    printf '1: Bad   2: Fine   3: Good   0: Dismiss\n\n\n'
    printf '%s\n' "$BOX"
    printf '❯\xc2\xa0\n'
    printf '%s\n' "$BOX"
    printf '  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt\n'
}

composer=""
survey_shown=0
in_survey=0
render_idle "$composer"

# The survey is a hotkey menu (no Enter needed) — just like Claude
# Code's real permission dialogs ("1. Yes  2. Yes, and don't ask again  3.
# No"), which react immediately to a single keypress. Therefore
# the survey branch reads ONE character (read -n 1), while the normal composer
# waits line by line for Enter (real claude-cli behaviour for text input).
while true; do
    if [ "$in_survey" = "1" ]; then
        IFS= read -r -n 1 key || break
        if [ "$key" = "0" ]; then
            in_survey=0
            render_idle "$composer"
        else
            in_survey=0
            clear
            printf '\n[ERROR SIMULATION] A wrong key would have passed here as a rating: %s\n' "$key"
            render_idle "$composer"
        fi
        continue
    fi
    IFS= read -r line || break
    composer=""
    if [ "$survey_shown" = "0" ]; then
        survey_shown=1
        in_survey=1
        render_survey
    else
        render_idle "$composer"
    fi
done
