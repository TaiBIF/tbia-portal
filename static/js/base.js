var $csrf_token = $('[name="csrfmiddlewaretoken"]').attr("value");
var $lang = $('[name="lang"]').attr('value');

function toggleSearchBox() {
  if ($(window).width() < 999) {
    $('.top-toggle-btn').off('click');
    $('.top-toggle-btn').on('click', function () {
      $('.searchbox').slideToggle();
    });
  } else {
    $('.top-toggle-btn').off('click');
    $('.top-toggle-btn').on('click', function () {
      $('.searchbox .mb-btn').trigger('click');
    });
  }
}

toggleSearchBox();

$(window).on('resize', function () {
  toggleSearchBox();
});

function showLogin() {
  // 一般開啟登入視窗時不顯示下載提示，只有 login_next 會在呼叫前打開
  $('.login_pop .login_next_notice').addClass('d-none')

  if ($('input[name=is_authenticated]').val() != 'True') {
    $('.login_pop').removeClass('d-none');
    $('.login_pop .loginbox').addClass('d-none');
    $('.login_pop .login_area').removeClass('d-none')
  }
}

// 需登入才能下載的檔案（manager.views.private_media）：未登入會導到首頁並帶 login_next，
// 登入後（含 Google 登入）回到同一網址，再自動下載
$(function () {
  let params = new URLSearchParams(window.location.search)
  let next = params.get('login_next')
  // 只接受指定的站內路徑，避免被用來導向其他網站
  if (!next || next.includes('..') || !/^\/media\/(download\/sensitive|research_proposal|sensitive_report)\/[^\\]+$/.test(next)) return

  if ($('input[name=is_authenticated]').val() == 'True' && params.get('denied')) {
    // 目前帳號沒有權限：詢問是否登出並改用其他帳號
    let email = $('input[name=login_email]').val() || ''
    if (confirm(interpolate(gettext('目前登入的帳號 %s 沒有權限下載此檔案，要登出並改用其他帳號登入嗎？'), [email]))) {
      window.location.href = '/logout?login_next=' + encodeURIComponent(next)
    } else {
      history.replaceState(null, '', window.location.pathname)
    }
  } else if ($('input[name=is_authenticated]').val() == 'True') {
    params.delete('login_next')
    let query = params.toString()
    history.replaceState(null, '', window.location.pathname + (query ? '?' + query : ''))
    window.location.href = encodeURI(next).replace(/#/g, '%23').replace(/\?/g, '%3F')
  } else {
    showLogin()
    $('.login_pop .login_next_notice').removeClass('d-none')
  }
})

// 背景更新通知
function getCurrentNotif() {
  $.ajax({
    url: "/get_current_notif?lang=" + $lang,
    type: 'GET',
    success: function (response) {
      if (response.count > 0) {
        $('.num_message').html(response.count)
        $('.num_message').removeClass('d-none')
      } else {
        $('.num_message').addClass('d-none')
      }
      $('.message_list').html(response.notif)

      $('.redirectToAdmin').off('click')
      $('.redirectToAdmin').on('click', function () {

        let n_id = $(this).data('nid')
        $.ajax({
          url: `/update_this_read?n_id=${n_id}`,
          type: 'GET',
          success: function () { }
        })
        window.location = $(this).data('href')
      })
    }
  });
  if ($('input[name=is_authenticated]').val() == 'True') {
    setTimeout(getCurrentNotif, 60000);
  }
}

if ($('input[name=is_authenticated]').val() == 'True') {
  getCurrentNotif();
}

function isOverflown(element) {
  return element.scrollHeight > element.clientHeight || element.scrollWidth > element.clientWidth;
}

// var handleCaptchaExpired = function () {
//   window.has_grecaptcha = false;
// }

// var validateCaptcha = function () {
//   window.has_grecaptcha = true;
// }

// var CaptchaCallback = function () {
//   jQuery('.g-recaptcha').each(function (index, el) {
//     grecaptcha.render(el, {
//       'sitekey': jQuery(el).attr('data-sitekey'),
//       'theme': jQuery(el).attr('data-theme'),
//       'size': jQuery(el).attr('data-size'),
//     });
//   });

// };

// 單一英數字元不送出搜尋（全站共用，base.js 先於各頁 JS 載入）
function isTooShortLatin(v) {
  v = (v || '').trim()
  return v.length === 1 && /[A-Za-z0-9]/.test(v)
}

$(function () {

  $('.top_search_full_button').on('click', function () {
    $('#search_full_form_top').submit()
  })

  $('#search_full_form_top').on('submit', function (event) {
    event.preventDefault()

    if (isTooShortLatin($('.top_search_full_keyword').val())) {
      alert(gettext('英文關鍵字請輸入至少 2 個字元'))
      return
    }
    if ($('.top_search_full_keyword').val().length > 2000) {
      alert(gettext('您查詢的條件網址超過 2000 個字元，可能無法在所有瀏覽器中正常運作。'))
    } else {
      window.location = `/${$lang}/search/full?keyword=${$('.top_search_full_keyword').val().replace(/&/g, "%26")}`
    }

  })

  $('.language-item').on('click', function (event) {
    $('input[name=language]').val($(this).data('value'))
    console.log($('input[name=language]').val())
    $('#language-selected').submit()
  });

  if (!isOverflown($('.message_list')[0])) {
    $('.message_list li:last-child').addClass('box-radius-10px')
  }

  let selectBoxFP = new vanillaSelectBox("#feedback_partner", {
    "placeHolder": $('#feedback_partner').attr('placeholder'), search: false, disableSelectAll: true,
  });

  let selectBoxFT = new vanillaSelectBox("#feedback_type", {
    "placeHolder": $('#feedback_type').attr('placeholder'), search: false, disableSelectAll: true,
  });

  $('#feedback_partner').on('change', function () {
    if ($('#btn-group-feedback_partner .vsb-menu ul li.active').length > 0) {
      $('#btn-group-feedback_partner button span.title').addClass('black').removeClass('color-707070')
    } else {
      $('#btn-group-feedback_partner button span.title').addClass('color-707070').removeClass('black')
    }
  })

  $('#feedback_type').on('change', function () {
    if ($('#btn-group-feedback_type .vsb-menu ul li.active').length > 0) {
      $('#btn-group-feedback_type button span.title').addClass('black').removeClass('color-707070')
    } else {
      $('#btn-group-feedback_type button span.title').addClass('color-707070').removeClass('black')
    }
  })

  $('.back-to-index').on('click', function () {
    window.location.href = '/'
  })

  $('.forget-psw').on('click', function () {
    $('.login_pop .loginbox').addClass('d-none')
    $('.login_pop .password_area').removeClass('d-none')
  })

  $('.i-register').on('click', function () {
    // 移除原本的錯誤tag
    $('#registerForm .noticbox').addClass('d-none')

    $('.login_pop .loginbox').addClass('d-none')
    $('.login_pop .register_area').removeClass('d-none')
  })

  $('.back-login').on('click', function () {
    $('.login_pop .loginbox').addClass('d-none')
    $('.login_pop .login_area').removeClass('d-none')
  })

  $('.member_slimenu ul li').on('click', function () {
    window.location = $(this).data('href')
  })

  $('.redirectToAdmin').on('click', function () {

    let n_id = $(this).data('nid')
    $.ajax({
      url: `/update_this_read?n_id=${n_id}`,
      type: 'GET',
      success: function () { }
    })
    window.location = $(this).data('href')
  })

  $('.updateIsRead').on('click', function () {
    $.ajax({
      url: "/update_is_read",
      type: 'GET',
      success: function () {
        $('.message_list li .dottt, .num_message, .noti-dottt').addClass('d-none')
      }
    });
  })

  $('.showFeedback').on('click', function () {
    $('.feedback-pop').removeClass('d-none')
  })

  $('.showLogin').on('click', function () {
    showLogin()
  })

  $('.login-onclick').on('click', function () {
    login()
  })

  $('.register-onclick').on('click', function () {
    register()
  })

  $('.feedback-pop .send').on('click', function () {

    // 如果登入的話就不用再驗證recaptcha
    if ((!$('input[name=is_authenticated]').val() && !$('#feedback_form [name="cf-turnstile-response"]').val()) | (!$('#feedback_form select[name=partner_id]').val()) |
    // if ((!$('input[name=is_authenticated]').val() && !window.has_grecaptcha) | (!$('#feedback_form select[name=partner_id]').val()) |
      (!$('#feedback_form select[name=type]').val()) | (!validateEmail($('#feedback_form input[name=email]').val())) |
      (!$('#feedback_form textarea[name=content]').val())) {
      alert(gettext('請完整填寫表格並檢查Email格式是否正確'))

    } else {

      $.ajax({
        url: "/send_feedback",
        data: $('#feedback_form').serialize() + '&csrfmiddlewaretoken=' + $csrf_token,
        type: 'POST',
      })
        .done(function (response) {
          alert(gettext('謝謝您的回饋，我們將會儘速回覆'))
          $('.feedback-pop').addClass('d-none')
          if (typeof turnstile !== 'undefined' && $('#feedback_form .cf-turnstile').length) {
            turnstile.reset('#feedback_form .cf-turnstile')
          }
        })
        .fail(function (xhr, status, errorThrown) {
          alert(gettext('發生未知錯誤！請聯絡管理員'))
          console.log('Error: ' + errorThrown + 'Status: ' + xhr.status)
          $('.feedback-pop').addClass('d-none')
          if (typeof turnstile !== 'undefined' && $('#feedback_form .cf-turnstile').length) {
            turnstile.reset('#feedback_form .cf-turnstile')
          }
        })
    }

  })

  $('.google_login').on('click', function () {

    let next_url = window.location.pathname;

    if ('URLSearchParams' in window) {
      var searchParams = new URLSearchParams(window.location.search)
      next_url = window.location.pathname + '?' + searchParams.toString();
    }

    $('#googleForm').attr('action', "/accounts/google/login/?next=" + "/login/google/callback?next2=" + encodeURIComponent(next_url))
    $('#googleForm').submit()

  })

  $('.resetbtn').on('click', function () {
    $.ajax({
      url: "/send_reset_password",
      data: { 'email': $('input[name=reset_email]').val(), csrfmiddlewaretoken: $csrf_token },
      type: 'POST',
      dataType: 'json',
    })
      .done(function (response) {
        alert(gettext(response.message))
      })
      .fail(function (xhr, status, errorThrown) {
        alert(gettext('發生未知錯誤！請聯絡管理員'))
        console.log('Error: ' + errorThrown + 'Status: ' + xhr.status)
        $('.login_pop').addClass('d-none')

      })
  })

  gsap.registerPlugin(ScrollTrigger);

  ScrollTrigger.create({
    trigger: ".section_2",
    start: "top-=45% top",
    onEnter: function () {
      $(".section_2").addClass("vivi");
    },
  });
  ScrollTrigger.create({
    trigger: ".section_3",
    start: "top-=80% top",
    onEnter: function () {
      $(".section_3").addClass("vivi");
    },
  });
  ScrollTrigger.create({
    trigger: ".section_4",
    start: "top-=80% top",
    onEnter: function () {
      $(".section_4").addClass("vivi");
    },
  });
});

window.addEventListener('error', function (event) {
  $(".loading_area").addClass('d-none');
})

$(function () {
  $(window).resize(function () {
    if ($(window).width() > 768) {
      $('.mb_bmenu').hide()
      $('.hmenu').removeClass('active')
    }
  })

  $(".hmenu").on("click", function () {
    $(".hmenu").toggleClass("active");
    $(".mb_bmenu").slideToggle();
  });
});

$('.ringbox').on('click', function () {
  if ($(this).hasClass('mb_open')) {
    $(this).removeClass('mb_open');
  } else {
    $(this).addClass('mb_open');
  }
}).children('.messagebox .message_list').click(function () {
  return false;
});

$('.rd_mb_two_menu_li').on('click', function (event) {
  event.preventDefault();
  if ($(this).closest('li').hasClass('now')) {
    $(this).removeClass('now');
    $(this).find('.mbmu2').slideUp();
  } else {
    $(this).addClass('now');
    $(this).find('.mbmu2').slideDown();
  }
});

$(".mbmu2 a").on('click', function () {
  window.location = this.href;
})

$(".popbg .xx").click(function (e) {
  if ($(e.target).hasClass("xx")) $(".popbg").addClass('d-none');
});

// LOGIN 
//https://emailregex.com
function validateEmail(inputText) {
  let mailformat = /(?:[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*|"(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21\x23-\x5b\x5d-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])*")@(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?|\[(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?|[a-z0-9-]*[a-z0-9]:(?:[\x01-\x08\x0b\x0c\x0e-\x1f\x21-\x5a\x53-\x7f]|\\[\x01-\x09\x0b\x0c\x0e-\x7f])+)\])/
  if (inputText.match(mailformat)) {
    return true
  } else {
    return false
  }
}

// Function to check letters and numbers
function checkPasswordStr(inputText) {
  let letterNumber = /^[0-9a-zA-Z]{6,10}$/
  if (inputText.match(letterNumber)) {
    return true
  } else {
    return false
  }
}

function login() {

  // remove all notice first
  $('#loginForm .noticbox').addClass('d-none')

  let checked = true

  if (!validateEmail($('#loginForm input[name=email]').val())) { // check email
    $('#loginForm input[name=email]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  // if (!window.has_grecaptcha) { // check robot
  //   $('#loginForm .g-recaptcha').next('.noticbox').removeClass('d-none')
  //   checked = false
  // }
  if (!$('#loginForm [name="cf-turnstile-response"]').val()){ // check robot
    $('#loginForm .cf-turnstile').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if (!checkPasswordStr($('#loginForm input[name=password]').val())) { // check password
    $('#loginForm input[name=password]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if (checked) {
    $.ajax({
      url: "/login",
      data: $('#loginForm').serialize(),
      type: 'POST',
      dataType: 'json',
    })
      .done(function (response) {

        if (response.status == 'success') {
          location.reload()
        } else {
          alert(gettext(response.message))
          if (typeof turnstile !== 'undefined') {
            turnstile.reset('#loginForm .cf-turnstile')
          }

        }
      })
      .fail(function (xhr, status, errorThrown) {
        alert(gettext('發生未知錯誤！請聯絡管理員'))
        console.log('Error: ' + errorThrown + 'Status: ' + xhr.status)
        $('.login_pop').addClass('d-none')
      })
  }
}

function register() {
  // remove all notice first
  $('#registerForm .noticbox').addClass('d-none')

  let checked = true

  if (!$('#registerForm input[name=name]').val()) { // check name
    $('#registerForm input[name=name]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if (!validateEmail($('#registerForm input[name=email]').val())) { // check email
    $('#registerForm input[name=email]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if (!checkPasswordStr($('#registerForm input[name=password]').val())) { // check password
    $('#registerForm input[name=password]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if ($('#registerForm input[name=password]').val() != $('#registerForm input[name=repassword]').val()) { // check repassword
    $('#registerForm input[name=repassword]').next('.noticbox').removeClass('d-none')
    checked = false
  }

  if (checked) {
    $.ajax({
      url: "/register",
      data: $('#registerForm').serialize(),
      type: 'POST',
      dataType: 'json',
    })
      .done(function (response) {

        if (response.status == 'success') {
          window.location.href = `/${$lang}/register/verification`;

        } else {
          alert(gettext(response.message))
          $('.login_pop').addClass('d-none')
        }

      })
      .fail(function (xhr, status, errorThrown) {
        alert(gettext('發生未知錯誤！請聯絡管理員'))
        console.log('Error: ' + errorThrown + 'Status: ' + xhr.status)
        $('.login_pop').addClass('d-none')
      })
  }
}

$('.login_pop').on('show', function () {
  $('.login_pop input').not('input[type="hidden"]').val('');
  $('.login_pop .noticbox').addClass('d-none')
})

document.querySelectorAll('.tooltip-wrapper').forEach(wrapper => {
  wrapper.addEventListener('mouseenter', () => {
    const rect = wrapper.getBoundingClientRect();
    const windowWidth = window.innerWidth;

    // 預估 Tooltip 寬度（約 150px，或動態取得）
    const estimatedWidth = 150;

    // 如果圖片右邊距離邊界的距離，小於預估寬度
    if (windowWidth - rect.right < estimatedWidth) {
      wrapper.classList.remove('pos-right');
      wrapper.classList.add('pos-left');
    } else {
      wrapper.classList.remove('pos-left');
      wrapper.classList.add('pos-right');
    }
  });
});