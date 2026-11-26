#!/usr/bin/env bash
# Проверка отслеживаемых/подготовленных файлов на секреты.
#   ./check_secrets.sh          — проверить то, что в git add
#   ./check_secrets.sh all      — проверить всё дерево (без .gitignore-мусора)
# Можно повесить как хук:  ln -sf ../../check_secrets.sh .git/hooks/pre-commit
set -u
cd "$(dirname "$0")"
mode=${1:-staged}
if [ "$mode" = staged ]; then
  files=$(git diff --cached --name-only --diff-filter=ACM 2>/dev/null)
else
  files=$(git ls-files --cached --others --exclude-standard 2>/dev/null)
fi
[ -z "$files" ] && { echo 'файлов нет — проверять нечего'; exit 0; }

patterns=(
'[?&](md5|token|sign|sig|auth)=[A-Za-z0-9_%+/=-]{8,}'
'sessionid=[a-z0-9]{16,}'
'(password|passwd|secret|SMB_PASS)[[:space:]]*[=:][[:space:]]*[^[:space:]%"${]{8,}'
'-----BEGIN [A-Z ]*PRIVATE KEY-----'
'ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}'
'(api|access|client)[_.-]?secret[_.-]?key?[[:space:]]*[=:]'
'[a-z0-9._%+-]+@[a-z0-9.-]+\.(ru|com|net|org)'          # личные почты (смягчите по вкусу)
'Пугач|companyitem=[0-9]{4,}'                            # персональные адресные данные этого проекта
)
status=0
for p in "${patterns[@]}"; do
  hit=$(echo "$files" | grep -vE 'check_secrets\.sh' | xargs grep -InE -- "$p" 2>/dev/null \
        | grep -vE 'REPLACE_ME|example|\.env\.example|ПРИМЕР|Example' || true)
  if [ -n "$hit" ]; then
    echo "⚠️  паттерн: $p"
    echo "$hit" | head -8
    status=1
  fi
done
[ $status -eq 0 ] && echo '✅ секретов не найдено'
exit $status
