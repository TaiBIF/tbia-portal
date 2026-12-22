"""後台與敏感資料申請的權限判斷，view 一律從這裡取用，不要相信前端傳入的 user_id / partner_id / email"""
from manager.models import SearchQuery, SensitiveDataResponse
from pages.models import News


def is_system_admin(user):
    return user.is_authenticated and user.is_system_admin


def is_partner_member(user):
    """單位帳號或單位管理員"""
    return bool(user.is_authenticated and user.partner_id and (user.is_partner_account or user.is_partner_admin))


def partner_news_queryset(user):
    """單位後台可列出、修改、撤回的消息：單位管理員為目前單位全部，單位帳號為目前單位中自己申請的"""
    if not is_partner_member(user):
        return News.objects.none()
    news = News.objects.filter(partner_id=user.partner_id)
    return news if user.is_partner_admin else news.filter(user_id=user.id)


def reviewer_partner_id(user):
    """可審核敏感資料的單位 id（單位管理員、狀態通過、非合作夥伴），不符合回 None"""
    if (user.is_authenticated and user.is_partner_admin and user.status == 'pass'
            and user.partner_id and not user.partner.is_collaboration):
        return user.partner_id
    return None


def can_review_response(user, sdr):
    """秘書處的審核（partner 為空）限系統管理員；單位的審核限該單位管理員"""
    if sdr.partner_id is None:
        return is_system_admin(user)
    return sdr.partner_id == reviewer_partner_id(user)


def is_request_reviewer(user, query_ids):
    """系統管理員，或其單位是這些申請的審核單位"""
    if is_system_admin(user):
        return True
    partner_id = reviewer_partner_id(user)
    return bool(partner_id) and SensitiveDataResponse.objects.filter(query_id__in=query_ids, partner_id=partner_id).exists()


def owns_sensitive_query(user, query_id):
    return user.is_authenticated and SearchQuery.objects.filter(query_id=query_id, type='sensitive', user_id=user.id).exists()
