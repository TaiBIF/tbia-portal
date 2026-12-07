""" python manage.py regenerate_sensitive <query_id> [<query_id> ...] [--dry-run]

一次性：重新產出先前因系統問題未完成（停在「處理中」）的單次使用敏感資料檔案，
寄出的申請結果通知會在開頭加上延遲說明。

- 只處理 type=sensitive、狀態為「處理中」或「失敗」、且所有審核單位都已審核完畢的申請
- 工作排進背景佇列由 worker 執行；失敗時一樣會通知系統管理員，可在 /admin/django_q/failure/ 重新送出
- 先用 --dry-run 確認清單，再實際執行
"""
from django.core.management.base import BaseCommand

from conf.background import run_heavy
from conf.settings import env
from data.views import generate_sensitive_csv
from manager.models import SearchQuery, SensitiveDataResponse

HOSTS = {'stag': ('https', 'dev.tbiadata.tw'), 'prod': ('https', 'tbiadata.tw')}


class Command(BaseCommand):
    help = '一次性：重新產出先前未完成的敏感資料檔案，並寄出附延遲說明的結果通知'

    def add_arguments(self, parser):
        parser.add_argument('query_ids', nargs='+', help='檔案編號（query_id）')
        parser.add_argument('--dry-run', action='store_true', help='只列出會處理的申請，不實際產檔寄信')

    def handle(self, *args, query_ids, dry_run, **options):
        scheme, host = HOSTS.get(env('ENV'), ('http', '127.0.0.1:8000'))
        queued = 0

        for qid in query_ids:
            sq = SearchQuery.objects.filter(query_id=qid, type='sensitive').select_related('user').first()
            if not sq:
                self.stdout.write(f'[略過] {qid}：找不到這筆敏感資料申請')
                continue
            label = f'{qid}（#{sq.personal_id}，{sq.user.email}）'
            if sq.status not in ('pending', 'fail'):
                self.stdout.write(f'[略過] {label}：目前狀態為 {sq.get_status_display()}，不需重新產出')
                continue
            # 與逾期審核排程相同的判斷：排除已轉交的機關計畫審核單
            if SensitiveDataResponse.objects.filter(query_id=qid, status='pending').exclude(is_transferred=True).exists():
                self.stdout.write(f'[略過] {label}：仍有單位尚未審核')
                continue

            results = SensitiveDataResponse.objects.filter(query_id=qid).exclude(is_transferred=True, partner_id__isnull=True)
            summary = '、'.join(f"{r.partner.select_title if r.partner else 'TBIA'}:{r.get_status_display()}" for r in results)
            if dry_run:
                self.stdout.write(f'[將處理] {label}：{summary}')
                continue

            run_heavy(generate_sensitive_csv, qid, scheme, host, True, query_id=qid)
            queued += 1
            self.stdout.write(f'[已排入] {label}：{summary}')

        if not dry_run:
            self.stdout.write(f'共排入 {queued} 筆，完成後申請人會收到附延遲說明的結果通知；可用 worker log 或 /admin/django_q/ 查看進度')
