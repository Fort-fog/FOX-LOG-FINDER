#!/usr/bin/env bash
#
# find-logs.sh — поиск лог-файлов установленных приложений в Ubuntu (v1.3.0).
#
# Режимы:
#   обычный отчёт; --stream (для GUI); --monitor [N] (мониторинг роста);
#   --follow ФАЙЛ (следить за новым содержимым); --search ПАТTERN (искать
#   текст внутри журналов); их комбинации.
#
# Ищет в стандартных местах: /var/log, /var/tmp, /run/log, /var/snap, /var/crash,
# каталоги контейнеров docker (если есть), а также в домашнем каталоге
# (.local/state, .local/share, .cache, .var/app — flatpak, snap, .config).
# Находит файлы *.log, *.log.*, *.out, *.err, *.trace, *.crash, *.journal,
# syslog*, messages* и любые файлы внутри каталогов с именем log/logs.
# Дополнительно показывает объём бинарного журнала systemd (journalctl).
#
# Ошибки доступа НЕ скрываются: показываются первые 5 уникальных на каталог
# и общее количество. Для полного доступа запустите через sudo.
# При запуске через sudo домашний каталог реального пользователя берётся из
# SUDO_USER (HOME может указывать на /root) — пользовательские логи не теряются.
# Внутренние журналы баз данных (LevelDB-файлы вида 000003.log в профилях
# браузеров и т.п.) исключаются; см. --include-db-journals.
# Временные файлы на диск не пишутся: весь конвейер выполняется в памяти.
#
# Использование: см. --help. Только чтение, ничего не изменяет.
# Автор: по запросу оператора, декабрь 2026. Свободное использование.

set -uo pipefail

VERSION="1.3.0"

usage() {
  cat <<USAGE
find-logs.sh ${VERSION} — поиск лог-файлов установленных приложений (Ubuntu)

Использование: $(basename "$0") [ОПЦИИ]

Опции:
  -p, --path DIR       дополнительный каталог поиска (можно указать несколько раз)
  -s, --min-size SIZE  минимальный размер файла, «не меньше SIZE».
                       Дроби и суффиксы: 512, 1K, 10kb, 1.5M, 2GiB, 1G
  -d, --days N         показывать только файлы, изменённые за последние N дней
  -t, --top N          показать только N самых крупных результатов (0 — все)
      --sort SIZE|TIME порядок сортировки: SIZE (по умолчанию) или TIME
      --no-journal     не выводить справку по журналу systemd
      --no-home        не искать в домашнем каталоге (быстрее на больших дисках)
      --include-db-journals  показывать внутренние журналы баз данных
                            (LevelDB-файлы вида 000003.log — обычно служебный мусор)
      --stream           выводить результаты по мере нахождения (TSV-строки со
                         служебными строками #ROOT и #DONE). Предназначен для
                         графического интерфейса; консольный отчёт не печатается
      --monitor [СЕК]    мониторинг роста: каждый СЕК секунд (по умолчанию 5)
                         показывать, какие журналы выросли/появились/исчезли;
                         остановка по Ctrl+C
      --follow ФАЙЛ      следить за новым содержимым ФАЙЛА (tail -F); можно
                         несколько --follow; в сочетании с --search стримить
                         только подходящие строки
      --search ПАТTERN   искать ПАТTERN (регексп ERE, регистр не важен) внутри
                         найденных журналов; вывод: путь:строка:содержимое
      --max-hits N       ограничить число совпадений для --search (0 — без лимита)
  -o, --output FILE    записать полный результат в файл (человекочитаемая таблица)
  -h, --help           эта справка
  -V, --version        версия скрипта

Ошибки доступа к каталогам показываются в stderr (не скрываются);
для их обхода запустите скрипт через sudo. Временные файлы не создаются.

Примеры:
  $(basename "$0")                              # все найденные логи, сортировка по размеру
  $(basename "$0") -s 100K -d 30                # не меньше 100 КБ, изменённые за месяц
  $(basename "$0") -t 20 -o ~/logs.txt          # топ-20 и сохранить в файл
  $(basename "$0") -p /opt/myapp --min-size 1.5M
  $(basename "$0") --no-home                    # только системные каталоги
USAGE
}

die() { echo "Ошибка: $*" >&2; exit 1; }

parse_size() { # "1.5M"/"10KB"/"512" -> байты
  local raw=$1 num mult=1 re='^[0-9]+([.][0-9]+)?$'
  [[ -n $raw ]] || die "--min-size требует значение"
  raw=${raw,,}
  case $raw in
    *kib) mult=1024;            num=${raw%kib} ;;
    *kb)  mult=1024;            num=${raw%kb} ;;
    *k)   mult=1024;            num=${raw%k} ;;
    *mib) mult=1048576;         num=${raw%mib} ;;
    *mb)  mult=1048576;         num=${raw%mb} ;;
    *m)   mult=1048576;         num=${raw%m} ;;
    *gib) mult=1073741824;      num=${raw%gib} ;;
    *gb)  mult=1073741824;      num=${raw%gb} ;;
    *g)   mult=1073741824;      num=${raw%g} ;;
    *tib) mult=1099511627776;   num=${raw%tib} ;;
    *tb)  mult=1099511627776;   num=${raw%tb} ;;
    *t)   mult=1099511627776;   num=${raw%t} ;;
    *)    num=$raw ;;
  esac
  [[ $num =~ $re ]] || die "неверный размер: $1 (примеры: 512, 1K, 10KB, 1.5M, 2G)"
  awk -v n="$num" -v m="$mult" 'BEGIN { printf "%d", n * m }'
}

# ---------- разбор аргументов ----------
EXTRA_ROOTS=()
MIN_BYTES=0
DAYS=0
TOP=0
SORT_BY="size"
OUTPUT=""
WITH_JOURNAL=1
WITH_HOME=1
DB_JOURNALS=0
STREAM=0
MONITOR=0
MONITOR_INTERVAL=5
FOLLOW_FILES=()
SEARCH_PATTERN=""
MAX_HITS=0

while (( $# )); do
  case $1 in
    -p|--path)     [[ ${2:-} ]] || die "--path требует каталог"; EXTRA_ROOTS+=("$2"); shift 2 ;;
    -s|--min-size) MIN_BYTES=$(parse_size "${2:-}"); shift 2 ;;
    -d|--days)     [[ ${2:-} =~ ^[0-9]+$ ]] || die "--days требует число"; DAYS=$2; shift 2 ;;
    -t|--top)      [[ ${2:-} =~ ^[0-9]+$ ]] || die "--top требует число"; TOP=$2; shift 2 ;;
    --sort)        SORT_BY=${2,,}; [[ $SORT_BY == size || $SORT_BY == time ]] || die "--sort: только SIZE или TIME"; shift 2 ;;
    --no-journal)  WITH_JOURNAL=0; shift ;;
    --no-home)     WITH_HOME=0; shift ;;
    --include-db-journals) DB_JOURNALS=1; shift ;;
    --stream)        STREAM=1; shift ;;
    --monitor)
      MONITOR=1
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then MONITOR_INTERVAL=$2; shift; fi
      shift ;;
    --follow)      [[ ${2:-} ]] || die "--follow требует файл"; FOLLOW_FILES+=("$2"); shift 2 ;;
    --search)      [[ ${2:-} ]] || die "--search требует шаблон"; SEARCH_PATTERN=$2; shift 2 ;;
    --max-hits)    [[ ${2:-} =~ ^[0-9]+$ ]] || die "--max-hits требует число"; MAX_HITS=$2; shift 2 ;;
    -o|--output)   OUTPUT=${2:?--output требует файл}; shift 2 ;;
    -h|--help)     usage; exit 0 ;;
    -V|--version)  echo "find-logs.sh $VERSION"; exit 0 ;;
    *) die "неизвестная опция: $1 (см. --help)" ;;
  esac
done

# ---------- каталоги поиска ----------
ROOTS=(/var/log /var/tmp /run/log /var/snap /var/crash)
[[ -d /var/lib/docker/containers ]] && ROOTS+=(/var/lib/docker/containers)
# Домашний каталог пользователя, стоящего за sudo: при EUID=0 и заданном
# SUDO_USER берётся из /etc/passwd. Аргументы вместо прямого чтения EUID/
# SUDO_USER — для тестируемости. Путь в stdout, иначе пусто.
sudo_invoked_home() { # $1 — EUID, $2 — SUDO_USER
  local euid=$1 sudo_user=$2 uh
  [[ $euid -eq 0 && -n $sudo_user && $sudo_user != root ]] || return 0
  uh=$(getent passwd "$sudo_user" | cut -d: -f6)
  [[ -n $uh && -d $uh ]] && echo "$uh"
}

# Домашние каталоги. При запуске через sudo переменная HOME может указывать
# на /root, и пользовательские логи «терялись». Поэтому при EUID=0 и заданном
# SUDO_USER дополнительно берём домашний каталог реального пользователя.
# Несуществующие подкаталоги молча пропускаются (без сообщений «Пропущено»).
if (( WITH_HOME )); then
  declare -A _seen_home=()
  _add_home_roots() {
    local h=$1 sub
    [[ -z $h || -n ${_seen_home[$h]:-} ]] && return 0
    [[ -d $h ]] || return 0
    _seen_home[$h]=1
    for sub in .local/state .local/share .cache .var/app snap .config; do
      [[ -d $h/$sub ]] && ROOTS+=("$h/$sub")
    done
  }
  _add_home_roots "${HOME:-}"
  _sudo_uh=$(sudo_invoked_home "$EUID" "${SUDO_USER:-}")
  if [[ -n $_sudo_uh ]]; then
    echo "sudo: использую также домашний каталог пользователя ${SUDO_USER}: $_sudo_uh" >&2
    _add_home_roots "$_sudo_uh"
  fi
  unset -f _add_home_roots
  unset _sudo_uh
fi
ROOTS+=("${EXTRA_ROOTS[@]+"${EXTRA_ROOTS[@]}"}")

NAME_PATTERNS=( -iname '*.log' -o -iname '*.log.*' -o -iname '*.log-[0-9]*'
                -o -iname '*.out' -o -iname '*.out.*'
                -o -iname '*.err' -o -iname '*.err.*'
                -o -iname '*.trace' -o -iname '*.crash'
                -o -iname '*.journal' -o -iname '*.journal~'
                -o -iname 'syslog' -o -iname 'syslog.*'
                -o -iname 'messages' -o -iname 'messages.*' )

# Обработчик stderr от find: не скрывает ошибки, а показывает сводку.
report_stderr() { # $1 — каталог; читает stderr из stdin
  awk -v root="$1" -v cmd="$(basename "$0")" '
    {
      msg=$0
      sub(/^find: +/, "", msg)
      if (!(msg in seen)) {
        seen[msg]
        n++
        if (n <= 5) printf "предупреждение [%s]: %s\n", root, msg > "/dev/stderr"
      }
      total++
    }
    END {
      if (total > 5) printf "…и ещё %d таких сообщений (каталог %s). Полные права: sudo %s\n", total - 5, root, cmd > "/dev/stderr"
    }
  '
}

scan_root() {
  local root=$1
  if [[ ! -d $root ]]; then
    echo "Пропущено (каталог не найден): $root" >&2
    return 0
  fi
  # один обработчик stderr на каталог (общий счётчик ошибок, без дублей)
  exec 3> >(report_stderr "$root")
  # 1) именованные лог-файлы
  find "$root" -xdev \
       \( -path '*/node_modules' -o -path '*/.git' -o -path '*/__pycache__' \) -prune -o \
       \( -type f \( "${NAME_PATTERNS[@]}" \) \
          -printf '%s\t%T@\t%p\t%TY-%Tm-%Td %TH:%TM\n' \) \
       2>&3
  # 2) любое содержимое вложенных каталогов с именем log / logs
  find "$root" -xdev -mindepth 1 -type d \( -iname log -o -iname logs \) -print0 \
       2>&3 |
  while IFS= read -r -d '' d; do
    find "$d" -xdev -type f -printf '%s\t%T@\t%p\t%TY-%Tm-%Td %TH:%TM\n' \
         2>&3
  done
  exec 3>&-
}

# ---------- режим --follow: tail -F (с опциональным фильтром --search) ----------
if (( ${#FOLLOW_FILES[@]} )); then
  for f in "${FOLLOW_FILES[@]}"; do
    [[ -e $f ]] || echo "предупреждение: файл пока не существует: $f" >&2
  done
  if [[ -n $SEARCH_PATTERN ]]; then
    tail -n 20 -F -- "${FOLLOW_FILES[@]}" | grep -iE --line-buffered -- "$SEARCH_PATTERN"
  else
    tail -n 20 -F -- "${FOLLOW_FILES[@]}"
  fi
  exit 0
fi

# ---------- режим --monitor: периодическое сравнение размеров ----------
if (( MONITOR )); then
  [[ -n $SEARCH_PATTERN ]] && die "--search нельзя совместить с --monitor"
  declare -A mon_prev=()
  mon_scan() {
    { for r in "${ROOTS[@]}"; do scan_root "$r"; done; } |
      awk -F'\t' -v db="$DB_JOURNALS" '
        !seen[$3]++ && (db == 1 || $3 !~ /\/[0-9][0-9][0-9][0-9][0-9][0-9]\.log$/) {
          printf "%s\t%s\n", $3, $1
        }'
  }
  MON_CHANGED=0
  mon_diff() {
    local path size prev now_map_str
    local -A now_map=()
    while IFS=$'\t' read -r path size; do
      now_map[$path]=$size
      if [[ -z ${mon_prev[$path]+x} ]]; then
        printf '  новый:      %s (%s)\n' "$path" "$(numfmt --to=iec-i --suffix=B "$size" 2>/dev/null || echo "${size}B")"
        MON_CHANGED=$((MON_CHANGED + 1))
      elif (( size > mon_prev[$path] )); then
        printf '  рост +%-9s %s (итого %s)\n' \
          "$(numfmt --to=iec-i --suffix=B $((size - mon_prev[$path])) 2>/dev/null || echo "+$((size - mon_prev[$path]))B")" \
          "$path" "$(numfmt --to=iec-i --suffix=B "$size" 2>/dev/null || echo "${size}B")"
        MON_CHANGED=$((MON_CHANGED + 1))
      elif (( size < mon_prev[$path] )); then
        printf '  изменён:    %s (было %s, стало %s — возможна ротация)\n' \
          "$path" \
          "$(numfmt --to=iec-i --suffix=B "${mon_prev[$path]}" 2>/dev/null || echo "${mon_prev[$path]}B")" \
          "$(numfmt --to=iec-i --suffix=B "$size" 2>/dev/null || echo "${size}B")"
        MON_CHANGED=$((MON_CHANGED + 1))
      fi
    done < <(mon_scan)
    for path in "${!mon_prev[@]}"; do
      [[ -n ${now_map[$path]+x} ]] || { printf '  исчез:      %s\n' "$path"; MON_CHANGED=$((MON_CHANGED + 1)); }
    done
    mon_prev=()
    for path in "${!now_map[@]}"; do mon_prev[$path]=${now_map[$path]}; done
  }
  trap 'echo; echo "Мониторинг остановлен."; exit 0' INT
  echo "Мониторинг роста журналов: интервал ${MONITOR_INTERVAL} c, остановка по Ctrl+C"
  mon_diff >/dev/null   # первый срез — молча
  echo "Базовый срез: ${#mon_prev[@]} файл(ов). Рост показывается со следующего цикла."
  while true; do
    echo "=== $(date '+%Y-%m-%d %H:%M:%S') ==="
    MON_CHANGED=0
    mon_diff
    (( MON_CHANGED == 0 )) && echo "  без изменений"
    sleep "$MONITOR_INTERVAL"
  done
fi

# ---------- сбор, дедупликация и фильтрация (без временных файлов) ----------
NOW=$(date +%s)

# ---------- режим --search: grep внутри найденных журналов ----------
if [[ -n $SEARCH_PATTERN ]]; then
  echo "Поиск «$SEARCH_PATTERN» в найденных журналах (регистр не важен)…" >&2
  {
    for r in "${ROOTS[@]}"; do scan_root "$r"; done
  } | awk -F'\t' -v db="$DB_JOURNALS" '
        !seen[$3]++ && (db == 1 || $3 !~ /\/[0-9][0-9][0-9][0-9][0-9][0-9]\.log$/) {
          printf "%s\0", $3
        }
        END { printf "\n" > "/dev/stderr" }
      ' 2>/dev/null |
  xargs -0 -r grep -inHE -- "$SEARCH_PATTERN" 2>/dev/null |
  { if (( MAX_HITS > 0 )); then head -n "$MAX_HITS"; else cat; fi; }
  echo "Поиск завершён." >&2
  exit 0
fi

# Режим --stream: те же поиск/дедупликация/фильтрация, но строки выводятся по
# мере нахождения (для графического интерфейса). Формат: служебные строки
# «#ROOT\tкаталог» и «#DONE\tвсего», данные — как в обычном режиме.
if (( STREAM )); then
  {
    for r in "${ROOTS[@]}"; do
      printf '#ROOT\t%s\n' "$r"
      scan_root "$r"
    done
  } | awk -F'\t' -v min="$MIN_BYTES" -v days="$DAYS" -v now="$NOW" -v db="$DB_JOURNALS" '
      /^#/ { print; fflush(); next }
      !seen[$3]++ && $1+0 >= min && (days == 0 || now - $2 <= days * 86400) &&
        (db == 1 || $3 !~ /\/[0-9][0-9][0-9][0-9][0-9][0-9]\.log$/) {
        print; c++; fflush()
      }
      END { printf "#DONE\t%d\n", c }
    '
  exit 0
fi

RESULT=$(
  {
    for r in "${ROOTS[@]}"; do scan_root "$r"; done
  } | sort -t$'\t' -k3,3 -u \
    | awk -F'\t' -v min="$MIN_BYTES" -v days="$DAYS" -v now="$NOW" -v db="$DB_JOURNALS" '
        $1+0 >= min && (days == 0 || now - $2 <= days * 86400) &&
        (db == 1 || $3 !~ /\/[0-9][0-9][0-9][0-9][0-9][0-9]\.log$/)
      '
)

TOTAL=$(awk -F'\t' 'NF {c++} END {print c + 0}' <<<"$RESULT")

if (( TOTAL == 0 )); then
  echo "Логи не найдены (попробуйте sudo или дополнительные пути через -p)."
else
  # сначала сортировка, затем отбор топ-N (иначе «топ» = первые N по пути)
  if [[ $SORT_BY == size ]]; then
    VIEW=$(sort -t$'\t' -k1,1nr <<<"$RESULT")
  else
    VIEW=$(sort -t$'\t' -k2,2nr <<<"$RESULT")
  fi
  if (( TOP > 0 )); then
    VIEW=$(head -n "$TOP" <<<"$VIEW")
  fi

  print_table() {
    awk -F'\t' '
      function h(s) {
        if (s >= 1073741824) return sprintf("%.1fG", s / 1073741824)
        if (s >= 1048576)    return sprintf("%.1fM", s / 1048576)
        if (s >= 1024)       return sprintf("%.1fK", s / 1024)
        return s "B"
      }
      BEGIN { printf "%-10s %-17s %s\n", "РАЗМЕР", "ИЗМЕНЁН", "ПУТЬ" }
      NF >= 4 && $3 != "" { printf "%-10s %-17s %s\n", h($1), $4, $3 }
    '
  }

  if [[ -n $OUTPUT ]]; then
    {
      echo "# find-logs.sh ${VERSION} — найдено: $TOTAL файл(ов), $(date '+%Y-%m-%d %H:%M:%S')"
      print_table <<<"$VIEW"
    } >"$OUTPUT" || die "не удалось записать $OUTPUT"
    echo "Результат сохранён: $OUTPUT"
  fi

  print_table <<<"$VIEW"

  SUM_BYTES=$(awk -F'\t' 'NF {s += $1} END {printf "%d", s}' <<<"$RESULT")
  echo
  echo "Итого: $TOTAL файл(ов), суммарный размер: $(numfmt --to=iec-i --suffix=B "$SUM_BYTES" 2>/dev/null || echo "${SUM_BYTES}B")."
fi

# ---------- журнал systemd ----------
if (( WITH_JOURNAL )); then
  echo
  if command -v journalctl >/dev/null 2>&1 && journalctl -q -n 1 --no-pager >/dev/null 2>&1; then
    echo "Журнал systemd (хранится в /var/log/journal или /run/log/journal, бинарный):"
    journalctl --disk-usage 2>/dev/null | sed 's/^/  /'
    echo "  Просмотр: journalctl -p err -b   |   загрузка: journalctl > journal.txt"
  else
    echo "Журнал systemd недоступен (система без systemd или нет доступа)."
  fi
fi
