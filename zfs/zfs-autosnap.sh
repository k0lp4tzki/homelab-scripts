#!/bin/bash
# ==========================================================================
# ZFS AUTOSNAP v2.0
# ==========================================================================
# Erstellt stündliche/tägliche/wöchentliche (optional monatliche) Snapshots
# für die unten aktivierten Datasets und löscht alte nach Retention.
#
# Tägliche/wöchentliche/monatliche Snapshots werden beim ersten Lauf des
# neuen Tages/der neuen Woche/des neuen Monats erstellt. Verpasste Läufe
# (Server aus, Zeitplan verschoben) werden also nachgeholt.
#
# Mail NUR wenn sich etwas ändert:
#   - ein Fehler tritt neu auf (Snapshot/Löschen fehlgeschlagen,
#     Dataset fehlt, Pool zu voll),
#   - ein Fehler ist behoben (Entwarnung),
#   - ein kritischer Fehler ist nach REMIND_HOURS immer noch offen.
# Keine tägliche "alles OK"-Mail: Snapshot-Anzahl und -Platz stehen im
# Wochenbericht von zfs-monitor.sh.
#
# Aufruf:
#   zfs-autosnap.sh            normaler Lauf (für den Zeitplan, stündlich)
#   zfs-autosnap.sh --dry-run  nichts anlegen/löschen/senden, nur anzeigen
#   zfs-autosnap.sh --status   Übersicht: Snapshots und Platz je Dataset,
#                              verwaiste Auto-Snapshots
#   zfs-autosnap.sh --reset    gespeicherten Fehlerstatus löschen
# ==========================================================================

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# ===== KONFIGURATION =====
# Eigene Werte gehören in die Config-Datei, nicht ins Skript. Sie wird als Bash
# eingelesen und überschreibt die Standardwerte unten. Vorlage:
# zfs-autosnap.conf.example
CONFIG_FILE="${CONFIG_FILE:-/boot/extra/zfs-autosnap/zfs-autosnap.conf}"

# DATASETS["pool/dataset"]="TRUE" = Snapshots für genau dieses Dataset (nicht
# rekursiv), FALSE = keine. Nicht aufgeführte Datasets werden ignoriert.
declare -A DATASETS

# shellcheck disable=SC1090
[[ -f "$CONFIG_FILE" ]] && source "$CONFIG_FILE"

# Retention: so viele Snapshots je Art behalten. 0 = Art abgeschaltet
# (es wird weder angelegt noch gelöscht).
KEEP_HOURLY="${KEEP_HOURLY:-24}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
KEEP_MONTHLY="${KEEP_MONTHLY:-0}"

# Ab dieser Pool-Belegung (%) keine NEUEN Snapshots mehr, alte werden aber
# weiter nach Retention gelöscht, damit der Pool nicht vollläuft.
# 0 = nie pausieren.
PAUSE_CAPACITY="${PAUSE_CAPACITY:-95}"

# Mail
EMAIL="${EMAIL:-}"                     # Empfänger, Pflicht
SENDER="${SENDER:-$EMAIL}"             # Absender
REMIND_HOURS="${REMIND_HOURS:-24}"   # offene kritische Fehler erneut melden (0 = nie)

# Status liegt auf dem Flash, damit er Reboots überlebt. Geschrieben wird nur,
# wenn sich etwas ändert (schont den USB-Stick).
STATE_DIR="${STATE_DIR:-/boot/extra/zfs-autosnap}"
STATE_FILE="$STATE_DIR/problems.tsv"
LAST_ALERT_FILE="$STATE_DIR/last_alert"

CLASSES="hourly daily weekly monthly"

# ===== ARGUMENTE =====
DRY_RUN=no
MODE=run
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=yes ;;
    --status)  MODE=status ;;
    --reset)   rm -f "$STATE_FILE" "$LAST_ALERT_FILE"; echo "Status zurückgesetzt."; exit 0 ;;
    *) echo "Unbekannte Option: $arg" >&2; exit 1 ;;
  esac
done

if (( ${#DATASETS[@]} == 0 )); then
  echo "FEHLER: keine DATASETS konfiguriert ($CONFIG_FILE)" >&2; exit 1
fi
if [[ -z "$EMAIL" && "$MODE" == run && "$DRY_RUN" == no ]]; then
  echo "FEHLER: EMAIL ist nicht gesetzt ($CONFIG_FILE)" >&2; exit 1
fi

# ===== HELPER =====
esc() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

human() {
  awk -v b="${1:-0}" 'BEGIN {
    split("B KiB MiB GiB TiB PiB", u, " "); i = 1
    while (b >= 1024 && i < 6) { b /= 1024; i++ }
    if (i == 1) printf "%d %s", b, u[i]; else printf "%.1f %s", b, u[i]
  }'
}

encode_subject() {
  # RFC 2047, damit Umlaute/Emojis im Betreff überall korrekt ankommen
  if LC_ALL=C grep -q '[^ -~]' <<<"$1"; then
    printf '=?UTF-8?B?%s?=' "$(printf '%s' "$1" | base64 -w0)"
  else
    printf '%s' "$1"
  fi
}

send_mail() {
  local subject="$1" body="$2"
  if [[ "$DRY_RUN" == yes ]]; then
    local f
    f="/tmp/zfs-autosnap-$(date +%H%M%S)-$RANDOM.html"
    printf '%s\n' "$body" > "$f"
    echo "  [dry-run] Betreff: $subject"
    echo "  [dry-run] Inhalt:  $f"
    return 0
  fi
  if ! command -v sendmail &>/dev/null; then
    echo "FEHLER: sendmail nicht verfügbar" >&2
    return 1
  fi
  {
    printf 'From: %s\nTo: %s\nSubject: %s\nDate: %s\n' \
      "$SENDER" "$EMAIL" "$(encode_subject "$subject")" "$(LC_ALL=C date -R)"
    printf 'MIME-Version: 1.0\nContent-Type: text/html; charset=UTF-8\nContent-Transfer-Encoding: 8bit\n\n'
    printf '%s\n' "$body"
  } | sendmail -t
}

keep_for() {
  case "$1" in
    hourly) echo "$KEEP_HOURLY" ;; daily) echo "$KEEP_DAILY" ;;
    weekly) echo "$KEEP_WEEKLY" ;; monthly) echo "$KEEP_MONTHLY" ;;
  esac
}

# Ist ein neuer Snapshot dieser Art fällig? $1=Art $2=Erstellzeit des neuesten (leer = keiner)
is_due() {
  local class=$1 newest=$2
  [[ -z "$newest" ]] && return 0
  case "$class" in
    hourly)  (( NOW - newest >= 3000 )) ;;   # 50 min, verträgt schwankende Startzeit
    daily)   [[ "$(date -d "@$newest" +%Y-%m-%d)" != "$(date -d "@$NOW" +%Y-%m-%d)" ]] ;;
    weekly)  [[ "$(date -d "@$newest" +%G-%V)" != "$(date -d "@$NOW" +%G-%V)" ]] ;;
    monthly) [[ "$(date -d "@$newest" +%Y-%m)" != "$(date -d "@$NOW" +%Y-%m)" ]] ;;
  esac
}

# Befehl ausführen (im Dry-Run nur anzeigen), Fehlermeldung landet in LAST_ERR
run() {
  if [[ "$DRY_RUN" == yes ]]; then
    echo "  [dry-run] $*"; LAST_ERR=""; return 0
  fi
  LAST_ERR=$("$@" 2>&1)
}

declare -A POOL_CAP=()
pool_cap() {
  local p=${1%%/*}
  [[ -n "${POOL_CAP[$p]}" ]] || POOL_CAP[$p]=$(zpool list -H -o capacity "$p" 2>/dev/null | tr -d '%')
  printf '%s' "${POOL_CAP[$p]}"
}

# Probleme: Schlüssel -> Schwere (WARN|CRIT) und Text
declare -A P_SEV=() P_TEXT=()
add_problem() {
  [[ -n "${P_SEV[$1]}" ]] && return   # erste Meldung pro Schlüssel gewinnt
  P_SEV[$1]=$2; P_TEXT[$1]=$3; echo "  $2: $3"
}
sev_icon()  { [[ "$1" == CRIT ]] && printf '🔴' || printf '🟠'; }
sev_color() { [[ "$1" == CRIT ]] && printf '#c0392b' || printf '#d68910'; }

# Aktive Datasets, sortiert
mapfile -t ACTIVE < <(for ds in "${!DATASETS[@]}"; do
  [[ "${DATASETS[$ds]^^}" == TRUE ]] && printf '%s\n' "$ds"; done | sort)
mapfile -t POOLS < <(for ds in "${!DATASETS[@]}"; do printf '%s\n' "${ds%%/*}"; done | sort -u)

# Übersicht je Dataset: Anzahl je Art, Alter des neuesten, Platz durch Snapshots
summary_rows() {  # $1=html|text
  local ds snaps line n c newest age used
  for ds in "${ACTIVE[@]}"; do
    snaps=$(zfs list -H -p -t snapshot -o name,creation -s creation -d 1 "$ds" 2>/dev/null)
    used=$(zfs get -H -p -o value usedbysnapshots "$ds" 2>/dev/null)
    line=""; newest=0
    for c in $CLASSES; do
      (( $(keep_for "$c") > 0 )) || continue
      n=$(grep -c "@$c-" <<<"$snaps")
      line+="${line:+ / }$n"
    done
    newest=$(awk -F'\t' '$1 ~ /@(hourly|daily|weekly|monthly)-/ {t = $2} END {print t + 0}' <<<"$snaps")
    if (( newest > 0 )); then age="$(( (NOW - newest) / 60 )) min"; else age="–"; fi
    if [[ "$1" == html ]]; then
      printf "<tr><td style='font-family:monospace'>%s</td><td align='right'>%s</td><td align='right'>%s</td><td align='right'>%s</td></tr>" \
        "$(esc "$ds")" "$line" "$age" "$(human "${used:-0}")"
    else
      printf '%-42s %-14s %-10s %s\n' "$ds" "$line" "$age" "$(human "${used:-0}")"
    fi
  done
}

class_header() {
  local c h=""
  for c in $CLASSES; do (( $(keep_for "$c") > 0 )) && h+="${h:+/}${c:0:1}"; done
  printf '%s' "$h"   # z. B. h/d/w
}

# ===== STATUS =====
if [[ "$MODE" == status ]]; then
  NOW=$(date +%s)
  echo "Retention: ${KEEP_HOURLY}h / ${KEEP_DAILY}d / ${KEEP_WEEKLY}w / ${KEEP_MONTHLY}m · Pause ab ${PAUSE_CAPACITY}%"
  echo
  printf '%-42s %-14s %-10s %s\n' "Dataset" "Anzahl $(class_header)" "neuester" "Platz durch Snapshots"
  summary_rows text
  echo
  echo "Pools:"
  for p in "${POOLS[@]}"; do
    zpool list -H "$p" &>/dev/null || { echo "  $p: nicht gefunden"; continue; }
    sp=$(zfs list -Hp -t filesystem,volume -o usedbysnapshots -r "$p" 2>/dev/null | awk '{s += $1} END {print s + 0}')
    echo "  $p: $(pool_cap "$p")% belegt, davon Snapshots (alle, nicht nur Autosnap): $(human "$sp")"
  done
  echo
  echo "Verwaiste Auto-Snapshots (Dataset nicht auf TRUE, werden nie gelöscht):"
  orphans=$(for p in "${POOLS[@]}"; do zfs list -H -t snapshot -o name -r "$p" 2>/dev/null; done \
    | grep -E '@(hourly|daily|weekly|monthly)-' | cut -d@ -f1 | sort | uniq -c \
    | while read -r n ds; do
        [[ "${DATASETS[$ds]^^}" == TRUE ]] || echo "  $ds: $n Snapshot(s)"
      done)
  echo "${orphans:-  keine}"
  [[ -n "$orphans" ]] && echo "  Ansehen: zfs list -t snapshot -o name,used,creation -d 1 <dataset>"
  exit 0
fi

# ===== HAUPTLAUF =====
# Keine parallelen Läufe
exec 9>/tmp/zfs-autosnap.lock
flock -n 9 || { echo "Läuft bereits, Abbruch."; exit 0; }

mkdir -p "$STATE_DIR"
HOST=$(hostname -s 2>/dev/null || hostname)
NOW=$(date +%s)
STAMP=$(date -d "@$NOW" +%Y-%m-%d_%H-%M)
CREATED=0; DELETED=0
echo "=== ZFS Autosnap: $(date -d "@$NOW" '+%Y-%m-%d %H:%M:%S') · ${#ACTIVE[@]} Datasets ==="

for ds in "${ACTIVE[@]}"; do
  if ! zfs list -H -o name "$ds" &>/dev/null; then
    add_problem "$ds:missing" WARN "$ds: Dataset existiert nicht (Name in DATASETS prüfen)"
    continue
  fi
  pool=${ds%%/*}
  cap=$(pool_cap "$ds")
  paused=no
  if (( PAUSE_CAPACITY > 0 )) && [[ "$cap" =~ ^[0-9]+$ ]] && (( cap >= PAUSE_CAPACITY )); then
    paused=yes
    add_problem "$pool:paused" CRIT "$pool: ${cap}% belegt, keine neuen Snapshots (Pause ab ${PAUSE_CAPACITY}%)"
  fi

  # Einmal pro Dataset abfragen statt alle Snapshots des Systems pro Art
  snaps=$(zfs list -H -p -t snapshot -o name,creation -s creation -d 1 "$ds" 2>/dev/null)
  made=""; gone=0; destroy_fail=0; destroy_err=""

  for class in $CLASSES; do
    keep=$(keep_for "$class")
    (( keep > 0 )) || continue
    list=$(awk -F'\t' -v p="$ds@$class-" 'index($1, p) == 1' <<<"$snaps")
    newest=$(tail -n1 <<<"$list" | cut -f2)

    if [[ "$paused" == no ]] && is_due "$class" "$newest"; then
      name="$ds@$class-$STAMP"
      # Gleicher Name möglich bei Zeitumstellung (02:xx doppelt) oder manuellem Lauf
      base=$name; i=2
      while cut -f1 <<<"$list" | grep -qxF "$name"; do name="$base-$i"; i=$((i + 1)); done
      if run zfs snapshot "$name"; then
        CREATED=$((CREATED + 1)); made+="${made:+, }$class"
        list+="${list:+$'\n'}$name"$'\t'"$NOW"
      else
        add_problem "$ds:create:$class" CRIT "$ds: $class-Snapshot fehlgeschlagen: ${LAST_ERR:-unbekannter Fehler}"
      fi
    fi

    # Retention: alles über die neuesten $keep hinaus löschen
    excess=$(( $(grep -c . <<<"$list") - keep ))
    (( excess > 0 )) || continue
    while IFS=$'\t' read -r snap _; do
      if run zfs destroy "$snap"; then
        DELETED=$((DELETED + 1)); gone=$((gone + 1))
      else
        destroy_fail=$((destroy_fail + 1))
        [[ -z "$destroy_err" ]] && destroy_err="${snap#*@}: ${LAST_ERR:-unbekannter Fehler}"
      fi
    done < <(head -n "$excess" <<<"$list")
  done

  (( destroy_fail > 0 )) && add_problem "$ds:destroy" WARN \
    "$ds: $destroy_fail alte(r) Snapshot(s) nicht löschbar, z. B. $destroy_err"
  echo "▶ $ds: ${made:-nichts fällig} angelegt, $gone gelöscht"
done

echo "Gesamt: $CREATED angelegt, $DELETED gelöscht"

# ===== ÄNDERUNGEN GEGENÜBER LETZTEM LAUF =====
declare -A O_SEV=() O_TEXT=()
if [[ -f "$STATE_FILE" ]]; then
  while IFS=$'\t' read -r k s t; do
    [[ -n "$k" ]] && { O_SEV[$k]=$s; O_TEXT[$k]=$t; }
  done < "$STATE_FILE"
fi

NEW=(); CHANGED=(); RESOLVED=()
for k in "${!P_SEV[@]}"; do
  if [[ -z "${O_SEV[$k]}" ]]; then NEW+=("$k")
  elif [[ "${O_SEV[$k]}" != "${P_SEV[$k]}" ]]; then CHANGED+=("$k"); fi
done
for k in "${!O_SEV[@]}"; do
  [[ -z "${P_SEV[$k]}" ]] && RESOLVED+=("$k")
done

OPEN_COUNT=${#P_SEV[@]}
CRIT_COUNT=0
for k in "${!P_SEV[@]}"; do [[ "${P_SEV[$k]}" == CRIT ]] && CRIT_COUNT=$((CRIT_COUNT + 1)); done

echo "Probleme offen: $OPEN_COUNT (kritisch: $CRIT_COUNT) | neu: ${#NEW[@]} | geändert: ${#CHANGED[@]} | behoben: ${#RESOLVED[@]}"

save_state() {
  local tmp="$STATE_FILE.tmp" k
  : > "$tmp"
  for k in "${!P_SEV[@]}"; do printf '%s\t%s\t%s\n' "$k" "${P_SEV[$k]}" "${P_TEXT[$k]//$'\n'/ }" >> "$tmp"; done
  mv -f "$tmp" "$STATE_FILE"
}

# ===== MAIL (Inline-Styles, damit es in jedem Mailclient passt) =====
TBL="style='border-collapse:collapse;width:100%;font-size:13px;margin:6px 0 18px 0' cellpadding='6' border='1' bordercolor='#ddd'"
TH="style='background:#f2f2f2;text-align:left'"

html_wrap() {  # $1=Titel $2=Farbe $3=Inhalt
  cat <<EOF
<!DOCTYPE html><html><head><meta charset='utf-8'></head>
<body style='font-family:Arial,Helvetica,sans-serif;color:#222;background:#f4f4f4;margin:0;padding:16px'>
<div style='background:#fff;max-width:820px;margin:0 auto;padding:18px 22px;border-top:4px solid $2;border-radius:6px'>
<h2 style='margin:0 0 4px 0;font-size:20px'>$1</h2>
<div style='color:#777;font-size:12px;margin-bottom:16px'>$HOST · $(date '+%d.%m.%Y %H:%M')</div>
$3
<div style='color:#999;font-size:11px;margin-top:20px;border-top:1px solid #eee;padding-top:8px'>
ZFS Autosnap · Retention ${KEEP_HOURLY}h / ${KEEP_DAILY}d / ${KEEP_WEEKLY}w / ${KEEP_MONTHLY}m · Pause ab ${PAUSE_CAPACITY}% · Status: $STATE_FILE
</div></div></body></html>
EOF
}

problem_list() {  # $1=Art (neu|geändert|behoben|offen), Rest=Keys
  local kind="$1"; shift
  local k sev txt out=""
  for k in "$@"; do
    if [[ "$kind" == behoben ]]; then
      out+="<tr><td>✅</td><td style='color:#1e8449'>behoben</td><td>$(esc "${O_TEXT[$k]}")</td></tr>"
    else
      sev=${P_SEV[$k]}; txt=${P_TEXT[$k]}
      [[ "$kind" == geändert ]] && txt+=" (vorher ${O_SEV[$k]})"
      out+="<tr><td>$(sev_icon "$sev")</td><td style='color:$(sev_color "$sev")'><b>$kind</b></td><td>$(esc "$txt")</td></tr>"
    fi
  done
  printf '%s' "$out"
}

changes_html() {
  local rows=""
  rows+=$(problem_list neu "${NEW[@]}")
  rows+=$(problem_list geändert "${CHANGED[@]}")
  rows+=$(problem_list behoben "${RESOLVED[@]}")
  [[ -n "$rows" ]] && printf '%s' "<h3 style='font-size:15px;margin:0'>Änderungen</h3><table $TBL>$rows</table>"
}

open_html() {
  local rows k others=()
  for k in "${!P_SEV[@]}"; do
    [[ " ${NEW[*]} ${CHANGED[*]} " == *" $k "* ]] || others+=("$k")
  done
  rows=$(problem_list offen "${others[@]}")
  [[ -n "$rows" ]] && printf '%s' "<h3 style='font-size:15px;margin:0'>Weiterhin offen</h3><table $TBL>$rows</table>"
}

summary_html() {
  printf '%s' "<h3 style='font-size:15px;margin:0'>Snapshots je Dataset</h3><table $TBL><tr><th $TH>Dataset</th><th $TH>Anzahl $(class_header)</th><th $TH>Neuester vor</th><th $TH>Platz durch Snapshots</th></tr>$(summary_rows html)</table>"
}

send_alert() {
  local subject color first=() max=WARN k
  # Kritisches zuerst, damit der Betreff das Wichtigste nennt
  for k in "${NEW[@]}" "${CHANGED[@]}"; do [[ "${P_SEV[$k]}" == CRIT ]] && { max=CRIT; first+=("$k"); }; done
  for k in "${NEW[@]}" "${CHANGED[@]}"; do [[ "${P_SEV[$k]}" == WARN ]] && first+=("$k"); done

  if (( ${#first[@]} > 0 )); then
    subject="$(sev_icon "$max") ZFS Autosnap $HOST: ${P_TEXT[${first[0]}]}"
    (( ${#first[@]} > 1 )) && subject+=" (+$(( ${#first[@]} - 1 )) weitere)"
    color=$(sev_color "$max")
  elif (( OPEN_COUNT > 0 )); then
    subject="🟠 ZFS Autosnap $HOST: ${#RESOLVED[@]} Problem(e) behoben, $OPEN_COUNT noch offen"
    color=$(sev_color WARN)
  else
    subject="✅ ZFS Autosnap $HOST: Entwarnung, alle Probleme behoben"
    color="#1e8449"
  fi
  # Betreff kurz halten, Fehlertexte von zfs können lang sein
  (( ${#subject} > 140 )) && subject="${subject:0:137}..."

  echo "📧 Alarm: $subject"
  send_mail "$subject" "$(html_wrap "$(esc "$subject")" "$color" "$(changes_html)$(open_html)$(summary_html)")"
}

send_reminder() {
  local subject="🔴 ZFS Autosnap $HOST: Erinnerung, $CRIT_COUNT kritische(s) Problem(e) weiterhin offen"
  echo "📧 Erinnerung: $subject"
  send_mail "$subject" "$(html_wrap "$(esc "$subject")" "$(sev_color CRIT)" "$(open_html)$(summary_html)")"
}

# ===== ENTSCHEIDUNG =====
if (( ${#NEW[@]} + ${#CHANGED[@]} + ${#RESOLVED[@]} > 0 )); then
  if send_alert; then
    [[ "$DRY_RUN" == yes ]] || { save_state; echo "$NOW" > "$LAST_ALERT_FILE"; }
  else
    echo "❌ Versand fehlgeschlagen, nächster Lauf versucht es erneut" >&2
  fi
elif (( REMIND_HOURS > 0 && CRIT_COUNT > 0 )); then
  last=$(cat "$LAST_ALERT_FILE" 2>/dev/null || echo 0)
  if (( NOW - ${last:-0} >= REMIND_HOURS * 3600 )); then
    send_reminder && [[ "$DRY_RUN" != yes ]] && echo "$NOW" > "$LAST_ALERT_FILE"
  else
    echo "📭 Keine Änderung (Erinnerung fällig in $(( (REMIND_HOURS * 3600 - NOW + last) / 3600 )) h)"
  fi
else
  echo "📭 Keine Änderung, keine Mail"
fi

echo "=== fertig ==="
