#!/bin/sh
# 0 16 * * * docker-compose exec web /code/cronjob.sh >> /tmp/stat.log 2>&1

python ./manage.py shell < ./scripts/system/check_file_expired.py
python ./manage.py shell < ./scripts/system/sensitive_request_review.py
# 放在逾期審核之後：找出「處理中」過久的下載／敏感資料申請，寄信給系統管理員
python ./manage.py check_stuck_tasks

