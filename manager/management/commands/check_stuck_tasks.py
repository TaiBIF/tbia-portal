""" python manage.py check_stuck_tasks [--hours 24] [--dry-run]

找出「處理中」過久的下載與敏感資料申請，彙整寄信給系統管理員（每日排程，見 cronjob.sh）。

- 資料／名錄下載：送出後超過 N 小時仍未完成
- 敏感資料申請：分兩種，審核中的申請不算卡住
    * 所有單位都已審核完畢、進入產檔流程，但最後一次審核後超過 N 小時仍未完成
    * 審核已過期限卻仍是待審核（代表每日的逾期審核排程沒有正常執行）
- 每筆會註明是否已有失敗紀錄（已寄過失敗通知），以及建議處理方式
- 沒有卡住的項目就不寄信；--dry-run 只印出結果
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db.models import Max
from django.utils import timezone
from django.utils.html import escape

from conf.settings import env
from manager.models import SearchQuery, SensitiveDataResponse, User


def to_local(t):
    """資料庫存 UTC（TIME_ZONE='UTC'），顯示時換成台灣時間，與後台一致"""
    return t.astimezone(ZoneInfo('Asia/Taipei')).strftime('%Y-%m-%d %H:%M')


class Command(BaseCommand):
    help = '找出「處理中」過久的下載與敏感資料申請，寄信給系統管理員'

    def add_arguments(self, parser):
        parser.add_argument('--hours', type=int, default=24, help='處理中超過幾小時算卡住，預設 24')
        parser.add_argument('--dry-run', action='store_true', help='只印出結果，不寄信')

    def handle(self, *args, hours, dry_run, **options):
        now = timezone.now()
        cutoff = now - timedelta(hours=hours)
        failed_ids = self.failed_query_ids()

        downloads, generating, overdue = [], [], []

        # 1. 資料／名錄下載
        for sq in SearchQuery.objects.filter(type__in=['record', 'taxon'], status='pending').select_related('user'):
            started = sq.modified or sq.created
            if started < cutoff:
                downloads.append((sq, started))

        # 2. 敏感資料申請：審核完畢才進入產檔流程
        for sq in SearchQuery.objects.filter(type='sensitive', status='pending').select_related('user'):
            responses = SensitiveDataResponse.objects.filter(query_id=sq.query_id)
            # 與產檔觸發條件相同：排除已轉交給各單位的秘書處審核單
            pending = responses.filter(status='pending').exclude(is_transferred=True)
            if pending.exists():
                late = pending.filter(due__lt=timezone.localdate())
                if late.exists():
                    overdue.append((sq, late.order_by('due').first().due))
                continue  # 審核中，不算卡住
            # 審核完成時間：最後一次審核；舊資料沒有記錄審核時間，改用申請時間
            reviewed = responses.aggregate(t=Max('modified'))['t']
            started = reviewed or sq.created
            if started < cutoff:
                generating.append((sq, f'審核完成 {to_local(started)}' if reviewed else f'申請時間 {to_local(started)}（無審核時間紀錄）'))

        total = len(downloads) + len(generating) + len(overdue)
        text = self.build_report(downloads, generating, overdue, failed_ids, hours)
        self.stdout.write(text['plain'] if total else f'沒有處理中超過 {hours} 小時的項目')
        if not total or dry_run:
            return

        from manager.views import send_notification
        admin_ids = list(User.objects.filter(is_system_admin=True).values_list('id', flat=True))
        if admin_ids:
            send_notification(admin_ids, text['html'], f'處理中過久的下載與申請（{total} 筆）')

    @staticmethod
    def failed_query_ids():
        """已有失敗紀錄（已寄過失敗通知、可在 admin 重新送出）的 query_id"""
        from django_q.models import Failure
        ids = set()
        for f in Failure.objects.all():
            args = f.args or []
            if len(args) > 2 and args[2]:
                ids.add(args[2])
        return ids

    @staticmethod
    def build_report(downloads, generating, overdue, failed_ids, hours):
        local = to_local
        host = env('PORTAL_HOST', default='')
        plain, html = [], []

        def section(title, rows, hint):
            if not rows:
                return
            plain.append(f'\n== {title}（{len(rows)} 筆）==')
            html.append(f'<b>{escape(title)}（{len(rows)} 筆）</b><br>{escape(hint)}<ul>')
            for line in rows:
                plain.append('  ' + line)
                html.append(f'<li>{escape(line)}</li>')
            html.append('</ul>')

        def mark(qid):
            return '；已有失敗紀錄，可在 admin 重新送出' if qid in failed_ids else ''

        section('資料／名錄下載', [
            f'{sq.query_id}（{sq.type} #{sq.personal_id}，{sq.user.email}）送出時間 {local(t)}{mark(sq.query_id)}'
            for sq, t in downloads],
            '有失敗紀錄的請至後台重新送出；沒有的請先確認 worker 是否正常（重啟 worker 會補跑中斷的工作）。')
        section('敏感資料：已審核完畢但檔案未產出', [
            f'{sq.query_id}（#{sq.personal_id}，{sq.user.email}）{t}{mark(sq.query_id)}'
            for sq, t in generating],
            '有失敗紀錄的請至後台重新送出；沒有的可用 python manage.py regenerate_sensitive <query_id> 重新產出並寄出附延遲說明的通知。')
        section('敏感資料：審核已逾期仍待審核', [
            f'{sq.query_id}（#{sq.personal_id}，{sq.user.email}）審核期限 {d}'
            for sq, d in overdue],
            '每日的逾期審核排程（sensitive_request_review.py）可能沒有正常執行，請檢查 cronjob。')

        header = f'以下項目「處理中」已超過 {hours} 小時，申請人端仍顯示「處理中」。'
        html_text = escape(header) + '<br><br>' + ''.join(html)
        html_text += f'<br>失敗紀錄：https://{host}/admin/django_q/failure/' if host else ''
        return {'plain': header + '\n' + '\n'.join(plain), 'html': html_text}