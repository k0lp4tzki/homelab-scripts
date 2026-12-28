#!/bin/bash
# ==========================================================================
# ZFS MONITOR v1.0
# ==========================================================================
# Ersetzt: ZFS Master Dashboard, ZFS Pool Health Check, ZFS Performance Monitor
#
# Läuft stündlich und schickt NUR dann eine Mail, wenn
#   - ein Problem neu auftritt oder schlimmer/besser wird (WARN <-> CRIT),
#   - ein Problem behoben ist (Entwarnung),
#   - optional: ein kritisches Problem nach REMIND_HOURS immer noch offen ist,
#   - einmal pro Woche: kompakte Übersicht (Health, Kapazität, Scrub,
#     Snapshots, ARC, Top-Datasets).
#
# Aufruf:
#   zfs-monitor.sh             normaler Lauf (für den Zeitplan)
#   zfs-monitor.sh --report    Wochenübersicht sofort senden
#   zfs-monitor.sh --dry-run   nichts senden, Mails als HTML nach /tmp schreiben
#   zfs-monitor.sh --reset     gespeicherten Problemstatus löschen
# ==========================================================================

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# ===== KONFIGURATION =====
# Eigene Werte gehören in die Config-Datei, nicht ins Skript. Sie wird als Bash
# eingelesen und überschreibt die Standardwerte unten. Vorlage:
# zfs-monitor.conf.example
CONFIG_FILE="${CONFIG_FILE:-/boot/extra/zfs-monitor/zfs-monitor.conf}"
# shellcheck disable=SC1090
[[ -f "$CONFIG_FILE" ]] && source "$CONFIG_FILE"

# Pflicht, durch Leerzeichen getrennt. Bewusst keine automatische Erkennung:
# ein nicht importierter Pool würde sonst einfach fehlen statt Alarm auszulösen.
POOLS="${POOLS:-}"
EMAIL="${EMAIL:-}"                     # Empfänger, Pflicht
SENDER="${SENDER:-$EMAIL}"             # Absender

REPORT_DAY="${REPORT_DAY:-1}"        # 1=Montag ... 7=Sonntag
REPORT_HOUR="${REPORT_HOUR:-7}"      # Wochenbericht frühestens ab dieser Stunde

WARN_CAPACITY="${WARN_CAPACITY:-80}"         # %
CRIT_CAPACITY="${CRIT_CAPACITY:-90}"         # %
WARN_FRAG="${WARN_FRAG:-50}"                 # % (nur Hinweis im Wochenbericht)
SCRUB_MAX_AGE_DAYS="${SCRUB_MAX_AGE_DAYS:-35}"  # älterer letzter Scrub = Warnung
REMIND_HOURS="${REMIND_HOURS:-24}"           # offene CRIT-Probleme erneut melden (0 = nie)
TOP_DATASETS="${TOP_DATASETS:-10}"

# Automatischer Scrub (ersetzt den ZFS Scrub Manager): startet einen Scrub,
# sobald der letzte älter als SCRUB_INTERVAL_DAYS ist. Nur im Zeitfenster
# SCRUB_WINDOW (Stunden von-bis), nur ein Pool gleichzeitig, der älteste zuerst.
AUTO_SCRUB="${AUTO_SCRUB:-yes}"
SCRUB_INTERVAL_DAYS="${SCRUB_INTERVAL_DAYS:-30}"
SCRUB_WINDOW="${SCRUB_WINDOW:-1-5}"

# Zusätzlich Unraid-Benachrichtigung (Glocke / Unraid-Agents) bei Alarmen
UNRAID_NOTIFY="${UNRAID_NOTIFY:-no}"

# Status liegt auf dem Flash, damit er Reboots überlebt. Geschrieben wird nur,
# wenn sich etwas ändert (schont den USB-Stick).
STATE_DIR="${STATE_DIR:-/boot/extra/zfs-monitor}"
STATE_FILE="$STATE_DIR/problems.tsv"
LAST_ALERT_FILE="$STATE_DIR/last_alert"
LAST_REPORT_FILE="$STATE_DIR/last_report"
ARCSTATS="${ARCSTATS:-/proc/spl/kstat/zfs/arcstats}"

# ===== ARGUMENTE =====
FORCE_REPORT=no
DRY_RUN=no
for arg in "$@"; do
  case "$arg" in
    --report)  FORCE_REPORT=yes ;;
    --dry-run) DRY_RUN=yes ;;
    --reset)   rm -f "$STATE_FILE" "$LAST_ALERT_FILE"; echo "Status zurückgesetzt."; exit 0 ;;
    *) echo "Unbekannte Option: $arg" >&2; exit 1 ;;
  esac
done

if [[ -z "$POOLS" ]]; then
  echo "FEHLER: keine POOLS konfiguriert ($CONFIG_FILE)" >&2; exit 1
fi
if [[ -z "$EMAIL" && "$DRY_RUN" == no ]]; then
  echo "FEHLER: EMAIL ist nicht gesetzt ($CONFIG_FILE)" >&2; exit 1
fi

# Keine parallelen Läufe
exec 9>/tmp/zfs-monitor.lock
flock -n 9 || { echo "Läuft bereits, Abbruch."; exit 0; }

mkdir -p "$STATE_DIR"
HOST=$(hostname -s 2>/dev/null || hostname)
NOW=$(date +%s)
echo "=== ZFS Monitor: $(date '+%Y-%m-%d %H:%M:%S') ==="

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
    f="/tmp/zfs-monitor-$(date +%H%M%S)-$RANDOM.html"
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

unraid_notify() {  # $1=alert|warning|normal  $2=Betreff  $3=Text
  [[ "$UNRAID_NOTIFY" == yes && "$DRY_RUN" != yes ]] || return 0
  local n=/usr/local/emhttp/webGui/scripts/notify
  [[ -x "$n" ]] && "$n" -e "ZFS Monitor" -s "$2" -d "$3" -i "$1" >/dev/null 2>&1
}

# Probleme: Schlüssel -> Schwere (WARN|CRIT) und Text
declare -A P_SEV=() P_TEXT=()
add_problem() { P_SEV[$1]=$2; P_TEXT[$1]=$3; echo "  $2: $3"; }

sev_icon()  { [[ "$1" == CRIT ]] && printf '🔴' || printf '🟠'; }
sev_color() { [[ "$1" == CRIT ]] && printf '#c0392b' || printf '#d68910'; }

# ===== DATEN SAMMELN =====
declare -A R_POOL=() R_SCRUB=() R_SNAP=() SCRUB_AGE=()
OK_POOLS=""
SCAN_RUNNING=no

for pool in $POOLS; do
  echo "▶ $pool"
  if ! zpool list -H "$pool" &>/dev/null; then
    add_problem "$pool:missing" CRIT "$pool: Pool nicht gefunden (nicht importiert?)"
    continue
  fi
  OK_POOLS+="$pool "

  read -r size alloc free cap frag health < <(zpool list -H -o size,allocated,free,capacity,fragmentation,health "$pool")
  cap=${cap%\%}; frag=${frag%\%}
  comp=$(zfs get -H -o value compressratio "$pool" 2>/dev/null)
  status_txt=$(zpool status -p "$pool" 2>/dev/null)

  # Health
  [[ "$health" != "ONLINE" ]] && add_problem "$pool:health" CRIT "$pool: Status $health"

  # Kapazität
  if [[ "$cap" =~ ^[0-9]+$ ]]; then
    if (( cap >= CRIT_CAPACITY )); then
      add_problem "$pool:capacity" CRIT "$pool: ${cap}% belegt (kritisch ab ${CRIT_CAPACITY}%)"
    elif (( cap >= WARN_CAPACITY )); then
      add_problem "$pool:capacity" WARN "$pool: ${cap}% belegt (Warnung ab ${WARN_CAPACITY}%)"
    fi
  fi

  # Lese-/Schreib-/Prüfsummenfehler der Geräte
  dev_errors=$(awk '
    /^[[:space:]]*NAME[[:space:]]+STATE/ { f = 1; next }
    f && NF == 0 { f = 0 }
    f && NF >= 5 && $3 ~ /^[0-9]+$/ { s += $3 + $4 + $5 }
    END { print s + 0 }' <<<"$status_txt")
  (( dev_errors > 0 )) && add_problem "$pool:deverrors" CRIT "$pool: $dev_errors Lese-/Schreib-/Prüfsummenfehler (zpool status -v $pool)"
  errline=$(grep -E '^errors:' <<<"$status_txt")
  if [[ -n "$errline" && "$errline" != *"No known data errors"* ]]; then
    add_problem "$pool:dataerrors" CRIT "$pool: ${errline#errors: }"
  fi

  # Scrub
  scan=$(awk '/^[[:space:]]*scan:/ { sub(/^[[:space:]]*scan:[[:space:]]*/, ""); print; exit }' <<<"$status_txt")
  scrub_txt="nie"; scrub_age="–"
  case "$scan" in
    *"scrub in progress"*)
      pct=$(grep -oE '[0-9.]+% done' <<<"$status_txt" | head -1)
      scrub_txt="🔄 läuft ${pct:+($pct)}"
      SCAN_RUNNING=yes
      ;;
    *"scrub repaired"*|*"scrub canceled"*)
      ts=$(date -d "${scan##* on }" +%s 2>/dev/null)
      if [[ -n "$ts" ]]; then
        age=$(( (NOW - ts) / 86400 ))
        scrub_age="$age Tage"
        scrub_txt="$(date -d "@$ts" '+%d.%m.%Y')"
        SCRUB_AGE[$pool]=$age
        (( age > SCRUB_MAX_AGE_DAYS )) && add_problem "$pool:scrubage" WARN "$pool: letzter Scrub vor $age Tagen (Grenze ${SCRUB_MAX_AGE_DAYS})"
      fi
      if [[ "$scan" == *"scrub canceled"* ]]; then
        scrub_txt+=" (abgebrochen)"
      else
        scrub_err=$(grep -oE 'with [0-9]+ errors' <<<"$scan" | grep -oE '[0-9]+')
        repaired=$(awk '{print $3}' <<<"$scan")
        scrub_txt+=" · repariert $repaired, $scrub_err Fehler"
        (( ${scrub_err:-0} > 0 )) && add_problem "$pool:scruberrors" CRIT "$pool: letzter Scrub fand $scrub_err Fehler"
      fi
      ;;
    *resilver*)
      scrub_txt="Resilver: ${scan#*resilver}"  # Scrub-Datum hier nicht ermittelbar
      [[ "$scan" == *"in progress"* ]] && SCAN_RUNNING=yes
      ;;
    *)
      add_problem "$pool:scrubage" WARN "$pool: noch nie gescrubbt"
      SCRUB_AGE[$pool]=999999
      ;;
  esac

  # Snapshots (-r statt grep-Präfix: zählt nur Snapshots dieses Pools)
  snap_count=$(zfs list -H -t snapshot -o name -r "$pool" 2>/dev/null | wc -l)
  snap_space=$(zfs list -Hp -t filesystem,volume -o usedbysnapshots -r "$pool" 2>/dev/null | awk '{s += $1} END {print s + 0}')

  frag_hint=""
  [[ "$frag" =~ ^[0-9]+$ ]] && (( frag >= WARN_FRAG )) && frag_hint=" ⚠️"
  cap_color="inherit"
  [[ "$cap" =~ ^[0-9]+$ ]] && (( cap >= WARN_CAPACITY )) && cap_color=$(sev_color WARN)
  [[ "$cap" =~ ^[0-9]+$ ]] && (( cap >= CRIT_CAPACITY )) && cap_color=$(sev_color CRIT)
  hicon="✅"; [[ "$health" != ONLINE ]] && hicon="🔴"

  R_POOL[$pool]="<td>$hicon <b>$pool</b></td><td>$health</td><td align='right'>$alloc / $size</td><td align='right' style='color:$cap_color'><b>${cap}%</b></td><td align='right'>$free</td><td align='right'>${frag}%$frag_hint</td><td align='right'>$comp</td>"
  R_SCRUB[$pool]="<td><b>$pool</b></td><td>$(esc "$scrub_txt")</td><td align='right'>$scrub_age</td>"
  R_SNAP[$pool]="<td><b>$pool</b></td><td align='right'>$snap_count</td><td align='right'>$(human "$snap_space")</td>"
done

# ===== AUTOMATISCHER SCRUB =====
if [[ "$AUTO_SCRUB" == yes ]]; then
  hour=$((10#$(date +%H))); w_from=${SCRUB_WINDOW%-*}; w_to=${SCRUB_WINDOW#*-}
  due_pool=""; due_age=-1
  for p in "${!SCRUB_AGE[@]}"; do
    (( SCRUB_AGE[$p] >= SCRUB_INTERVAL_DAYS && SCRUB_AGE[$p] > due_age )) && { due_pool=$p; due_age=${SCRUB_AGE[$p]}; }
  done
  if [[ -z "$due_pool" ]]; then
    :
  elif [[ "$SCAN_RUNNING" == yes ]]; then
    echo "🧹 Scrub für $due_pool fällig, wartet bis laufender Scrub/Resilver fertig ist"
  elif (( hour < w_from || hour > w_to )); then
    echo "🧹 Scrub für $due_pool fällig, startet im Zeitfenster ${SCRUB_WINDOW} Uhr"
  elif [[ "$DRY_RUN" == yes ]]; then
    echo "🧹 [dry-run] würde jetzt Scrub für $due_pool starten"
  elif zpool scrub "$due_pool"; then
    echo "🧹 Scrub für $due_pool gestartet"
    # Wird nicht mehr als überfällig gemeldet, Ergebnis prüft der nächste Lauf
    unset 'P_SEV[$due_pool:scrubage]' 'P_TEXT[$due_pool:scrubage]'
  else
    add_problem "$due_pool:scrubstart" WARN "$due_pool: Scrub konnte nicht gestartet werden"
  fi
fi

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
for k in "${!P_SEV[@]}"; do [[ "${P_SEV[$k]}" == CRIT ]] && ((CRIT_COUNT++)); done
STATE_CHANGED=no
(( ${#NEW[@]} + ${#CHANGED[@]} + ${#RESOLVED[@]} > 0 )) && STATE_CHANGED=yes

echo "Probleme offen: $OPEN_COUNT (kritisch: $CRIT_COUNT) | neu: ${#NEW[@]} | geändert: ${#CHANGED[@]} | behoben: ${#RESOLVED[@]}"

save_state() {
  local tmp="$STATE_FILE.tmp" k
  : > "$tmp"
  for k in "${!P_SEV[@]}"; do printf '%s\t%s\t%s\n' "$k" "${P_SEV[$k]}" "${P_TEXT[$k]}" >> "$tmp"; done
  mv -f "$tmp" "$STATE_FILE"
}

# ===== HTML-BAUSTEINE (Inline-Styles, damit es in jedem Mailclient passt) =====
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
ZFS Monitor · Schwellen: Kapazität ${WARN_CAPACITY}/${CRIT_CAPACITY}% · Scrub max. ${SCRUB_MAX_AGE_DAYS} Tage · Status: $STATE_FILE
</div></div></body></html>
EOF
}

problem_list() {  # Liste der Schlüssel als HTML-Zeilen; $1=Art (neu|geändert|behoben|offen), Rest=Keys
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
    # Neue/geänderte stehen schon unter "Änderungen"
    [[ " ${NEW[*]} ${CHANGED[*]} " == *" $k "* ]] || others+=("$k")
  done
  rows=$(problem_list offen "${others[@]}")
  [[ -n "$rows" ]] && printf '%s' "<h3 style='font-size:15px;margin:0'>Weiterhin offen</h3><table $TBL>$rows</table>"
}

pool_table() {
  local p rows=""
  for p in $OK_POOLS; do rows+="<tr>${R_POOL[$p]}</tr>"; done
  [[ -z "$rows" ]] && return
  printf '%s' "<h3 style='font-size:15px;margin:0'>Pools</h3><table $TBL><tr><th $TH>Pool</th><th $TH>Health</th><th $TH>Belegt</th><th $TH>Kap.</th><th $TH>Frei</th><th $TH>Frag.</th><th $TH>Kompr.</th></tr>$rows</table>"
}

# ===== ALARM-MAIL =====
send_alert() {
  local subject level body icon first max=WARN k
  # Kritisches zuerst, damit der Betreff das Wichtigste nennt
  first=()
  for k in "${NEW[@]}" "${CHANGED[@]}"; do [[ "${P_SEV[$k]}" == CRIT ]] && { max=CRIT; first+=("$k"); }; done
  for k in "${NEW[@]}" "${CHANGED[@]}"; do [[ "${P_SEV[$k]}" == WARN ]] && first+=("$k"); done

  if (( ${#first[@]} > 0 )); then
    icon=$(sev_icon "$max")
    subject="$icon ZFS $HOST: ${P_TEXT[${first[0]}]}"
    (( ${#first[@]} > 1 )) && subject+=" (+$(( ${#first[@]} - 1 )) weitere)"
    level=$([[ $max == CRIT ]] && echo alert || echo warning)
    color=$(sev_color "$max")
  elif (( OPEN_COUNT > 0 )); then
    subject="🟠 ZFS $HOST: ${#RESOLVED[@]} Problem(e) behoben, $OPEN_COUNT noch offen"
    level=warning; color=$(sev_color WARN)
  else
    subject="✅ ZFS $HOST: Entwarnung, alle Probleme behoben"
    level=normal; color="#1e8449"
  fi

  body=$(html_wrap "$(esc "$subject")" "$color" "$(changes_html)$(open_html)$(pool_table)")
  echo "📧 Alarm: $subject"
  unraid_notify "$level" "$subject" "$(for k in "${NEW[@]}" "${CHANGED[@]}"; do echo "${P_TEXT[$k]}"; done)"
  send_mail "$subject" "$body"
}

send_reminder() {
  local subject="🔴 ZFS $HOST: Erinnerung, $CRIT_COUNT kritische(s) Problem(e) weiterhin offen"
  local body
  body=$(html_wrap "$(esc "$subject")" "$(sev_color CRIT)" "$(open_html)$(pool_table)")
  echo "📧 Erinnerung: $subject"
  send_mail "$subject" "$body"
}

# ===== WOCHENBERICHT =====
report_due() {
  [[ "$FORCE_REPORT" == yes ]] && return 0
  local week dow hour
  week=$(date +%G-W%V); dow=$(date +%u); hour=$((10#$(date +%H)))
  [[ "$(cat "$LAST_REPORT_FILE" 2>/dev/null)" == "$week" ]] && return 1
  # Ab dem Berichtstag/-stunde; war der Server da aus, wird im Lauf der Woche nachgeholt
  (( dow > REPORT_DAY || (dow == REPORT_DAY && hour >= REPORT_HOUR) ))
}

send_report() {
  local subject status color content p rows

  if (( OPEN_COUNT == 0 )); then
    status="✅ alles OK"; color="#1e8449"
  elif (( CRIT_COUNT > 0 )); then
    status="🔴 $OPEN_COUNT offene(s) Problem(e)"; color=$(sev_color CRIT)
  else
    status="🟠 $OPEN_COUNT offene(s) Problem(e)"; color=$(sev_color WARN)
  fi
  subject="ZFS Wochenbericht $HOST KW $(date +%V): $status"

  content="$(changes_html)$(open_html)$(pool_table)"

  rows=""
  for p in $OK_POOLS; do rows+="<tr>${R_SCRUB[$p]}</tr>"; done
  [[ -n "$rows" ]] && content+="<h3 style='font-size:15px;margin:0'>Scrub</h3><table $TBL><tr><th $TH>Pool</th><th $TH>Letzter Scrub</th><th $TH>Alter</th></tr>$rows</table>"

  rows=""
  for p in $OK_POOLS; do rows+="<tr>${R_SNAP[$p]}</tr>"; done
  [[ -n "$rows" ]] && content+="<h3 style='font-size:15px;margin:0'>Snapshots</h3><table $TBL><tr><th $TH>Pool</th><th $TH>Anzahl</th><th $TH>Belegt durch Snapshots</th></tr>$rows</table>"

  if [[ -r "$ARCSTATS" ]]; then
    local arc
    arc=$(awk '$1=="size"{s=$3} $1=="c"{c=$3} $1=="c_max"{m=$3} $1=="hits"{h=$3} $1=="misses"{x=$3}
      END { printf "%s %s %s %.1f", s, c, m, (h + x > 0 ? h * 100 / (h + x) : 0) }' "$ARCSTATS")
    read -r a_size a_target a_max a_hit <<<"$arc"
    content+="<h3 style='font-size:15px;margin:0'>ARC-Cache</h3><table $TBL><tr><td>Größe</td><td align='right'>$(human "$a_size") (Ziel $(human "$a_target"), max. $(human "$a_max"))</td></tr><tr><td>Trefferquote seit Boot</td><td align='right'><b>${a_hit}%</b></td></tr></table>"
  fi

  rows=$(for p in $OK_POOLS; do zfs list -Hp -t filesystem,volume -o name,used -r "$p" 2>/dev/null; done \
    | awk -F'\t' '$1 ~ /\//' | sort -t$'\t' -k2,2nr | head -n "$TOP_DATASETS" \
    | while IFS=$'\t' read -r name used; do
        printf "<tr><td style='font-family:monospace'>%s</td><td align='right'>%s</td></tr>" "$(esc "$name")" "$(human "$used")"
      done)
  [[ -n "$rows" ]] && content+="<h3 style='font-size:15px;margin:0'>Größte Datasets</h3><table $TBL><tr><th $TH>Dataset</th><th $TH>Belegt (inkl. Kinder)</th></tr>$rows</table>"

  echo "📧 Wochenbericht: $subject"
  send_mail "$subject" "$(html_wrap "$(esc "$subject")" "$color" "$content")"
}

# ===== ENTSCHEIDUNG =====
if report_due; then
  # Bericht enthält auch die Änderungen, also keine separate Alarm-Mail
  if send_report; then
    [[ "$DRY_RUN" == yes ]] || date +%G-W%V > "$LAST_REPORT_FILE"
    if [[ "$STATE_CHANGED" == yes && "$DRY_RUN" != yes ]]; then
      save_state
      (( ${#NEW[@]} + ${#CHANGED[@]} > 0 )) && echo "$NOW" > "$LAST_ALERT_FILE"
    fi
  else
    echo "❌ Versand fehlgeschlagen, nächster Lauf versucht es erneut" >&2
  fi
elif [[ "$STATE_CHANGED" == yes ]]; then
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
