export default {
  async fetch(request) {
    const reqUrl = new URL(request.url);
    const target = reqUrl.searchParams.get("url");
    if (!target || !target.startsWith("https://steamcommunity.com/")) {
      return new Response("Invalid target URL", { status: 400 });
    }
    const headers = new Headers();
    headers.set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36");
    headers.set("Accept", "application/json, text/javascript, */*; q=0.01");
    headers.set("Accept-Language", "en-US,en;q=0.9");
    const cookie = request.headers.get("X-Steam-Cookie");
    if (cookie) {
      headers.set("Cookie", `steamLoginSecure=${cookie}`);
    }
    const resp = await fetch(target, { headers });
    const body = await resp.text();
    return new Response(body, {
      status: resp.status,
      headers: { "Content-Type": "application/json; charset=utf-8" }
    });
  }
};
