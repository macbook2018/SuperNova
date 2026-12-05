;(() => {
  const script = document.currentScript
  const site = script?.dataset.site
  if (!site || !/^[a-f0-9-]{36}$/i.test(site)) return
  const url = new URL('/web-chat/' + site + '/', script.src)
  const mount = () => {
    const button = document.createElement('button')
    button.type = 'button'
    button.textContent = '在线客服'
    button.setAttribute('aria-expanded', 'false')
    button.style.cssText =
      'position:fixed;bottom:16px;right:16px;z-index:2147483646;background:#106452;color:white;border:0;border-radius:24px;padding:12px 20px;cursor:pointer;font:600 16px system-ui'
    let frame
    button.onclick = () => {
      if (!frame) {
        frame = document.createElement('iframe')
        frame.title = '在线客服'
        frame.src = url.href
        frame.style.cssText =
          'position:fixed;bottom:72px;right:12px;width:min(420px,calc(100vw - 24px));height:min(640px,calc(100dvh - 88px));z-index:2147483645;background:white;border:1px solid #cadad1;border-radius:16px;box-shadow:0 6px 30px #153c3026'
        document.body.append(frame)
      } else frame.hidden = !frame.hidden
      button.setAttribute('aria-expanded', String(!frame.hidden))
      button.textContent = frame.hidden ? '在线客服' : '收起客服'
    }
    document.body.append(button)
  }
  if (document.body) mount()
  else document.addEventListener('DOMContentLoaded', mount, { once: true })
})()
