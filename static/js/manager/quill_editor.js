/*
 * 後台 Quill 2 編輯器共用設定（消息、相關資源）
 * - 存檔用 toSavedHtml()：Quill 2 會把項目符號列表存成 <ol><li data-list="bullet">，
 *   這裡轉回 Quill 1 的 <ul>/<ol> 格式，舊內容與前台樣式（quill-content.css）都不用改
 * - 載入既有內容用 setHtml()（Quill 2 已移除 pasteHTML）
 */
(function (window) {
  if (window.QuillResize && !Quill.imports['modules/resize']) {
    Quill.register('modules/resize', window.QuillResize.default || window.QuillResize)
  }

  // 分隔線 <hr>
  const BlockEmbed = Quill.import('blots/block/embed')
  class DividerBlot extends BlockEmbed { }
  DividerBlot.blotName = 'divider'
  DividerBlot.tagName = 'hr'
  Quill.register(DividerBlot)

  function insertDivider() {
    const range = this.quill.getSelection(true)
    this.quill.insertEmbed(range.index, 'divider', true, Quill.sources.USER)
    this.quill.setSelection(range.index + 1, Quill.sources.SILENT)
  }

  // 連結：選取文字時加連結；選取圖片時把圖片包在 <a> 裡
  function linkHandler() {
    const range = this.quill.getSelection()
    if (!range) return
    const [blot] = this.quill.getLeaf(range.index)
    const value = prompt(gettext('請輸入連結網址（留空則移除）'))
    if (value === null) return

    if (blot && blot.domNode && blot.domNode.tagName === 'IMG') {
      const img = blot.domNode
      if (img.parentNode.tagName === 'A') {
        if (value) {
          img.parentNode.setAttribute('href', value)
        } else {
          const parent = img.parentNode
          parent.parentNode.insertBefore(img, parent)
          parent.remove()
        }
      } else if (value) {
        const a = document.createElement('a')
        a.setAttribute('href', value)
        a.setAttribute('target', '_blank')
        img.parentNode.insertBefore(a, img)
        a.appendChild(img)
      }
    } else {
      this.quill.format('link', value || false)
    }
  }

  // 圖片：選檔後上傳到伺服器，再插入網址（取代 quill-image-uploader）
  function imageHandler(uploadUrl) {
    return function () {
      const quill = this.quill
      const input = document.createElement('input')
      input.type = 'file'
      input.accept = 'image/png, image/jpeg, image/gif, image/webp'
      input.onchange = function () {
        const file = input.files[0]
        if (!file) return
        const formData = new FormData()
        formData.append('image', file)
        formData.append('csrfmiddlewaretoken', $csrf_token)
        fetch(uploadUrl, { method: 'POST', body: formData })
          .then(r => r.json().then(j => ({ ok: r.ok, j })))
          .then(({ ok, j }) => {
            if (!ok || !j.data) throw new Error(j.message || 'Upload failed')
            const range = quill.getSelection(true)
            quill.insertEmbed(range.index, 'image', '/media/' + j.data.url, Quill.sources.USER)
            quill.setSelection(range.index + 1, Quill.sources.SILENT)
          })
          .catch(e => alert(e.message || gettext('發生未知錯誤！請聯絡管理員')))
      }
      input.click()
    }
  }

  window.createQuillEditor = function (selector, options) {
    options = options || {}
    const handlers = { link: linkHandler }
    const toolbar = [
      [{ 'size': [] }],
      ['bold', 'italic', 'underline', 'strike'].concat(options.divider ? ['blockquote', 'divider'] : []),
      [{ 'list': 'ordered' }, { 'list': 'bullet' }, { 'indent': '-1' }, { 'indent': '+1' }],
      [{ 'align': [] }],
      ['link', 'image', 'video']
    ]
    if (options.divider) handlers.divider = insertDivider
    if (options.uploadUrl) handlers.image = imageHandler(options.uploadUrl)

    const modules = { toolbar: { container: toolbar, handlers: handlers } }
    if (options.resize && Quill.imports['modules/resize']) {
      // 只調整圖片寬度（embedTags 留空：影片縮放會插入 <style>，被 CSP 擋下）
      modules.resize = { modules: ['Resize', 'DisplaySize', 'Toolbar'], embedTags: [], tools: ['left', 'center', 'right', 'full'] }
    }
    return new Quill(selector, { theme: 'snow', modules: modules })
  }

  window.setQuillHtml = function (quill, html) {
    quill.setContents([], Quill.sources.SILENT)
    if (html) quill.clipboard.dangerouslyPasteHTML(html, Quill.sources.SILENT)
  }

  // 轉成 Quill 1 格式的 HTML 存檔
  window.quillToSavedHtml = function (quill) {
    const root = quill.root.cloneNode(true)
    root.querySelectorAll('.ql-ui').forEach(el => el.remove())
    root.querySelectorAll('ol').forEach(function (ol) {
      let current = null
      Array.from(ol.children).forEach(function (li) {
        const type = li.getAttribute('data-list') === 'bullet' ? 'ul' : 'ol'
        if (!current || current.tagName.toLowerCase() !== type) {
          current = document.createElement(type)
          ol.parentNode.insertBefore(current, ol)
        }
        li.removeAttribute('data-list')
        current.appendChild(li)
      })
      ol.remove()
    })
    return root.innerHTML
  }
})(window)
