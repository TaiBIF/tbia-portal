"""上傳檔案檢查：副檔名白名單，並確認檔案開頭與副檔名相符"""
import os

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
PROPOSAL_EXTENSIONS = {'.pdf', '.doc', '.docx', '.odt'}
DOCUMENT_EXTENSIONS = PROPOSAL_EXTENSIONS | {
    '.ppt', '.pptx', '.odp', '.xls', '.xlsx', '.ods', '.csv', '.txt', '.json', '.xml', '.zip',
} | IMAGE_EXTENSIONS

_ZIP = (b'PK\x03\x04',)
_OLE = (b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1',)
_SIGNATURES = {
    '.jpg': (b'\xff\xd8\xff',), '.jpeg': (b'\xff\xd8\xff',),
    '.png': (b'\x89PNG\r\n\x1a\n',), '.gif': (b'GIF87a', b'GIF89a'), '.webp': (b'RIFF',),
    '.doc': _OLE, '.xls': _OLE, '.ppt': _OLE,
    '.docx': _ZIP, '.xlsx': _ZIP, '.pptx': _ZIP, '.odt': _ZIP, '.ods': _ZIP, '.odp': _ZIP, '.zip': _ZIP,
}


def upload_error(file, allowed):
    """不符合規定時回傳錯誤訊息，符合則回 None"""
    ext = os.path.splitext(file.name)[1].lower()
    if ext not in allowed:
        return '不支援的檔案格式，請上傳：' + '、'.join(sorted(e[1:] for e in allowed))
    head = file.read(1024)
    file.seek(0)
    if ext == '.pdf':
        ok = b'%PDF-' in head
    elif ext == '.webp':
        ok = head[:4] == b'RIFF' and head[8:12] == b'WEBP'
    elif ext in _SIGNATURES:
        ok = head.startswith(_SIGNATURES[ext])
    else:
        ok = True  # 純文字格式沒有固定的檔頭
    return None if ok else '檔案內容與副檔名不符'
