#!/bin/bash
#
# OPNsense fully-automatic firmware patch runner — for Unraid "User Scripts".
#
# Checks for and installs available minor updates on one or more OPNsense
# boxes, unattended. OPNsense reboots itself if the update requires it; the
# script waits for the box to come back and verifies the result.
# Major upgrades (e.g. 26.1 -> 26.7) are never installed, only logged.
#
# Notifications go to Unraid and (optionally) to a Discord webhook:
# patching started / patched / failed.
#
# ── SETUP ────────────────────────────────────────────────────────────────
# 1. On each OPNsense box: System > Access > Users > <api user> > API Keys
#    → Generate. Give that user the "System: Firmware" privilege.
# 2. In Discord: Channel settings > Integrations > Webhooks > New Webhook
#    → Copy Webhook URL.
# 3. Put credentials in a separate file, NOT in this script, so they don't
#    end up readable in the Unraid flash share / User Scripts UI history:
#
#       mkdir -p /mnt/user/appdata/opnsense-patch
#       nano /mnt/user/appdata/opnsense-patch/credentials.env
#       chmod 600 /mnt/user/appdata/opnsense-patch/credentials.env
#
#    See opnsense-patch.env.example for the content: the list HOSTS and one
#    key/secret pair per host (dots in the IP become underscores):
#       HOSTS=("192.168.1.2" "192.168.1.3")
#       CRED_192_168_1_2_KEY="..."
#       CRED_192_168_1_2_SECRET="..."
#       DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
#
#    Anyone who has the webhook URL can post to the channel, so treat it like
#    a password. Leave it out to disable Discord.
#
# 4. In Unraid → Settings → User Scripts, paste this script, set a schedule
#    (e.g. "Custom" cron, weekly maintenance window), and make sure
#    "Run in background" is off so the log is captured per run.
# ────────────────────────────────────────────────────────────────────────

set -uo pipefail  # no -e: we want to keep going / report failures per host

CRED_FILE="${CRED_FILE:-/mnt/user/appdata/opnsense-patch/credentials.env}"
HOSTS=()                  # set in CRED_FILE; patched one after another, never in parallel
POLL_INTERVAL=5
POLL_TIMEOUT=600          # seconds to wait for the update job to finish
REBOOT_POLL_TIMEOUT=390   # seconds to wait for the box to come back after a reboot
VERIFY_TRIES=10           # attempts for the final check (WAN may need a moment after boot)
VERIFY_INTERVAL=30        # seconds between those attempts
DISCORD_TRIES=12          # the internet may be down while the firewall reboots,
DISCORD_INTERVAL=10       # so retry a Discord message for about 2 minutes

LOG_PREFIX="[opnsense-patch]"
STOP_ON_FAILURE=1   # if a host fails, don't touch the remaining hosts

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $LOG_PREFIX $*"; }

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/}"
  s="${s//$'\t'/ }"
  printf '%s' "$s"
}

discord() {  # discord <title> <description> <start|normal|warning|alert>
  [[ -n "${DISCORD_WEBHOOK_URL:-}" ]] || return 0
  local icon color payload code try
  case "$3" in
    start)   icon="🔄"; color=3447003  ;;  # blue
    warning) icon="⚠️"; color=16763904 ;;  # yellow
    alert)   icon="❌"; color=15158332 ;;  # red
    *)       icon="✅"; color=3066993  ;;  # green
  esac
  payload=$(printf '{"username":"OPNsense Patch","embeds":[{"title":"%s %s","description":"%s","color":%d}]}' \
    "$icon" "$(json_escape "$1")" "$(json_escape "$2")" "$color")

  for (( try = 1; try <= DISCORD_TRIES; try++ )); do
    (( try > 1 )) && sleep "$DISCORD_INTERVAL"
    # URL is passed via stdin so the webhook secret doesn't show up in "ps"
    code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' -H "Content-Type: application/json" \
      -d "$payload" -K - <<< "url = \"$DISCORD_WEBHOOK_URL\"")
    case "$code" in
      2*)          return 0 ;;
      000|429|5*)  ;;        # offline, rate limited or Discord trouble: retry
      *)           break ;;  # e.g. 401/404: wrong or deleted webhook
    esac
  done
  log "Discord notification not delivered (HTTP $code): $1"
  return 1
}

notify() {  # notify <subject> <description> <start|normal|warning|alert>
  local subject="$1" desc="$2" level="${3:-normal}" unraid_level
  unraid_level="$level"
  [[ "$level" == "start" ]] && unraid_level="normal"
  log "NOTIFY[$level] $subject: $desc"
  if [[ -x /usr/local/emhttp/webGui/scripts/notify ]]; then
    /usr/local/emhttp/webGui/scripts/notify -e "OPNsense Patch" -s "$subject" -d "$desc" -i "$unraid_level"
  fi
  discord "$subject" "$desc" "$level" || true  # an undelivered message is not a patch failure
}

# api_call <endpoint> <max seconds> — sets LAST_CODE (HTTP status, 000 if
# unreachable) and LAST_BODY (JSON body).
# Always sends a valid (even if empty) JSON body — OPNsense returns
# "400 Invalid JSON syntax" if Content-Type: application/json is sent
# with no body at all.
api_call() {
  local resp
  resp=$(curl -s -k --connect-timeout 10 -m "$2" -u "${API_KEY}:${API_SECRET}" \
    -H "Content-Type: application/json" -d '{}' -w $'\n%{http_code}' \
    -X POST "https://${HOST}/api/core/firmware/$1")
  LAST_CODE=$(tail -n1 <<< "$resp")
  LAST_BODY=$(sed '$d' <<< "$resp")
}

# ok — true (0) if LAST_CODE is 2xx
ok() { [[ "$LAST_CODE" =~ ^2[0-9][0-9]$ ]]; }

# json_value <key> — first string value of that key in LAST_BODY
json_value() {
  grep -oE "\"$1\": *\"([^\"\\]|\\\\.)*\"" <<< "$LAST_BODY" | head -n1 \
    | sed 's/^"[^"]*": *"//; s/"$//; s/\\"/"/g'
}

# excerpt — LAST_BODY as short plain ASCII, safe to put into a notification
excerpt() { tr '\n' ' ' <<< "$LAST_BODY" | LC_ALL=C tr -cd '\40-\176' | cut -c1-300; }

# check_updates <tries> — asks OPNsense to check its mirror. Sets FW_STATUS:
#   update  = minor updates available
#   upgrade = only a major upgrade available
#   none    = up to date
# Returns 1 and sets FAIL_REASON if the check itself failed.
check_updates() {
  local try msg
  for (( try = 1; try <= $1; try++ )); do
    (( try > 1 )) && sleep "$VERIFY_INTERVAL"
    api_call status 300
    FW_STATUS=$(json_value status)
    # "last_check" is missing if OPNsense answered without having checked
    if ok && [[ "$FW_STATUS" =~ ^(update|upgrade|none)$ && "$LAST_BODY" == *'"last_check"'* ]]; then
      return 0
    fi
    msg=$(json_value status_msg)
    FAIL_REASON="${msg:-HTTP $LAST_CODE: $(excerpt)}"
    log "$HOST: update check failed (attempt $try/$1): $FAIL_REASON"
  done
  return 1
}

# wait_for_update — waits until firmware/update has finished, including the
# reboot OPNsense does on its own after a base/kernel update.
# Sets REBOOTED, or returns 1 and sets FAIL_REASON.
wait_for_update() {
  local deadline=$((SECONDS + POLL_TIMEOUT)) started=0 down=0 rebooting=0
  REBOOTED=0
  while (( SECONDS < deadline )); do
    sleep "$POLL_INTERVAL"
    api_call upgradestatus 30

    # Expected during an update: the web GUI is restarted, or the box reboots
    if [[ "$LAST_CODE" == "000" || "$LAST_CODE" == 5* ]]; then
      if (( ! down )); then
        down=1
        log "$HOST: not reachable (HTTP $LAST_CODE), GUI restart or reboot — waiting"
        (( deadline < SECONDS + REBOOT_POLL_TIMEOUT )) && deadline=$((SECONDS + REBOOT_POLL_TIMEOUT))
      fi
      continue
    fi
    if ! ok; then
      FAIL_REASON="Progress check failed, HTTP $LAST_CODE: $(excerpt)"
      return 1
    fi

    # The progress log still shows the previous job until ours has started,
    # so "done" only counts if the log belongs to the update.
    if [[ "$LAST_BODY" == *"GOT REQUEST TO UPDATE"* ]]; then
      started=1
      down=0
      case "$(json_value status)" in
        done)
          echo "$LAST_BODY"
          if [[ "$LAST_BODY" == *"Partial update failure"* ]]; then
            FAIL_REASON="OPNsense reported a partial update failure, see the update log on the box"
            return 1
          fi
          return 0
          ;;
        reboot)
          if (( ! rebooting )); then
            rebooting=1
            echo "$LAST_BODY"
            log "$HOST: update installed, OPNsense is rebooting"
          fi
          ;;
      esac
    elif (( started && down )); then
      # Reachable again and the progress log (in /tmp) is gone: it rebooted
      REBOOTED=1
      return 0
    fi
  done

  if (( down || rebooting )); then
    FAIL_REASON="Host did not come back within ${REBOOT_POLL_TIMEOUT}s, check it manually"
  elif (( ! started )); then
    FAIL_REASON="Update job did not start within ${POLL_TIMEOUT}s (is another firmware job running?)"
  else
    FAIL_REASON="Update did not finish within ${POLL_TIMEOUT}s, check it manually"
  fi
  return 1
}

patch_host() {  # patches $HOST, returns 1 on failure
  local var_suffix="${HOST//./_}" before after note
  local key_var="CRED_${var_suffix}_KEY" secret_var="CRED_${var_suffix}_SECRET"
  API_KEY="${!key_var:-}"
  API_SECRET="${!secret_var:-}"

  if [[ -z "$API_KEY" || -z "$API_SECRET" ]]; then
    log "No credentials for $HOST (expected \$$key_var / \$$secret_var) — skipping"
    notify "$HOST skipped" "No credentials found in $CRED_FILE" warning
    return 1
  fi

  log "=== $HOST: checking for updates ==="
  if ! check_updates 1; then
    notify "$HOST update check failed" "$FAIL_REASON" alert
    return 1
  fi
  echo "$LAST_BODY"
  before=$(json_value product_version)

  if [[ "$FW_STATUS" == "upgrade" ]]; then
    log "$HOST: no minor updates (version $before). Major upgrade to $(json_value upgrade_major_version) is available, install it manually"
    return 0
  elif [[ "$FW_STATUS" == "none" ]]; then
    log "$HOST: already up to date (version $before)"
    return 0
  fi

  note="no reboot expected"
  [[ "$(json_value status_reboot)" == "1" ]] && note="will reboot"
  notify "$HOST is being patched" "Installing updates on version $before, $note" start

  log "=== $HOST: installing updates (firmware/update) ==="
  api_call update 60
  if ! ok; then
    notify "$HOST patching failed" "Could not start the update, HTTP $LAST_CODE: $(excerpt)" alert
    return 1
  fi
  if ! wait_for_update; then
    notify "$HOST patching failed" "$FAIL_REASON" alert
    return 1
  fi

  log "=== $HOST: verifying result ==="
  if ! check_updates "$VERIFY_TRIES"; then
    notify "$HOST patching failed" "Update ran, but the final check failed. $FAIL_REASON" alert
    return 1
  fi
  echo "$LAST_BODY"
  after=$(json_value product_version)
  if [[ "$FW_STATUS" == "update" ]]; then
    notify "$HOST patching failed" "Update ran, but updates are still pending (version $after), check it manually" alert
    return 1
  fi

  note="no reboot required"
  (( REBOOTED )) && note="rebooted, host is back up"
  if [[ "$before" == "$after" ]]; then
    notify "$HOST patched" "Packages updated, version still $after, $note" normal
  else
    notify "$HOST patched" "Version $before -> $after, $note" normal
  fi
  return 0
}

if [[ ! -f "$CRED_FILE" ]]; then
  # The webhook URL is in that file too, so this one only reaches Unraid
  notify "Aborted" "Credentials file $CRED_FILE not found" alert
  exit 1
fi
# shellcheck disable=SC1090
source "$CRED_FILE"
if (( ${#HOSTS[@]} == 0 )); then
  notify "Aborted" "No HOSTS defined in $CRED_FILE" alert
  exit 1
fi

overall_failed=0
for HOST in "${HOSTS[@]}"; do
  if ! patch_host; then
    overall_failed=1
    if [[ "$STOP_ON_FAILURE" == "1" ]]; then
      log "Stopping after failure on $HOST, remaining hosts are not touched"
      break
    fi
  fi
done

if [[ "$overall_failed" == "1" ]]; then
  log "Completed with failures — see log above"
  exit 1
fi
log "All hosts processed successfully"
exit 0
