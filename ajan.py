import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 120
MAX_ITEMS_TOTAL = 60
MAX_DESC_LEN = 200
TURKEY_TZ = datetime.timezone(datetime.timedelta(hours=3))


class HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._chunks = []
        self._skip_depth = 0
        self._skip_tags = {"script", "style", "noscript", "head", "svg"}

    def handle_starttag(self, tag, attrs):
        if tag.lower() in self._skip_tags:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in self._skip_tags and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self):
        raw = " ".join(self._chunks)
        return re.sub(r"\s+", " ", html.unescape(raw)).strip()


class ResmiGazeteParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self._div_depth = 0
        self._in_fihrist_item = False
        self._item_depth = 0
        self._in_link = False
        self._current_href = ""
        self._current_text = []

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        attr_dict = dict(attrs)
        if tag_lower == "div":
            self._div_depth += 1
            classes = attr_dict.get("class", "").split()
            if not self._in_fihrist_item and "fihrist-item" in classes:
                self._in_fihrist_item = True
                self._item_depth = self._div_depth
        elif tag_lower == "a" and self._in_fihrist_item:
            href = attr_dict.get("href", "").strip()
            if href:
                self._in_link = True
                self._current_href = href
                self._current_text = []

    def handle_endtag(self, tag):
        tag_lower = tag.lower()
        if tag_lower == "a" and self._in_link:
            text = "".join(self._current_text).strip()
            if text and self._current_href:
                self.items.append((text, self._current_href))
            self._in_link = False
            self._current_href = ""
            self._current_text = []
        elif tag_lower == "div":
            if self._in_fihrist_item and self._div_depth == self._item_depth:
                self._in_fihrist_item = False
                self._item_depth = 0
            if self._div_depth > 0:
                self._div_depth -= 1

    def handle_data(self, data):
        if self._in_link:
            self._current_text.append(data)


def strip_html(raw_html):
    if not raw_html:
        return ""
    parser = HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def truncate_text(text, max_len=MAX_DESC_LEN):
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def read_lines_file(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def http_request(url, method="GET", headers=None, data=None, retries=2):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, data=data, headers=req_headers, method=method
            )
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw_bytes = resp.read()
                content_type = resp.headers.get("Content-Type", "")
                return raw_bytes, content_type
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2)
    raise last_error


def decode_bytes(raw_bytes, url=""):
    if "resmigazete.gov.tr" in url and "/eskiler/" in url:
        return raw_bytes.decode("windows-1254", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("windows-1254", errors="replace")


def local_tag(tag):
    return tag.split("}")[-1].lower() if "}" in tag else tag.lower()


def parse_rss_items(xml_bytes, source_name, max_items):
    text = decode_bytes(xml_bytes)
    root = ET.fromstring(text)
    entries = []
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag in ("item", "entry"):
            entries.append(elem)

    results = []
    for entry in entries[:max_items]:
        title = ""
        link = ""
        pub_date = ""
        description = ""
        item_source = source_name

        for child in entry:
            tag = local_tag(child.tag)
            child_text = (child.text or "").strip()
            if tag == "title" and not title:
                title = strip_html(child_text)
            elif tag == "link":
                href = child.attrib.get("href", "").strip()
                rel = child.attrib.get("rel", "alternate").strip()
                if href and (not link or rel == "alternate"):
                    link = href
                elif child_text and not link:
                    link = child_text
            elif tag in ("pubdate", "published", "updated", "date") and not pub_date:
                pub_date = child_text
            elif tag in ("description", "summary", "content", "encoded") and not description:
                description = strip_html(child_text)
            elif tag == "source" and child_text:
                item_source = f"{source_name} ({strip_html(child_text)})"

        if title and link:
            results.append(
                {
                    "title": title,
                    "link": link,
                    "date": pub_date,
                    "source": item_source,
                    "description": truncate_text(description),
                }
            )
    return results


def fetch_resmi_gazete(now_tr):
    date_param = now_tr.strftime("%Y-%m-%d")
    date_display = now_tr.strftime("%d.%m.%Y")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_param}"
    raw_bytes, _ = http_request(url)
    html_text = decode_bytes(raw_bytes, url)

    parser = ResmiGazeteParser()
    parser.feed(html_text)
    parser.close()

    items = []
    for raw_title, href in parser.items:
        clean_title = re.sub(r"^[\s\u2013\u2014-]+", "", html.unescape(raw_title)).strip()
        full_link = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
        if clean_title and full_link:
            items.append(
                {
                    "title": clean_title,
                    "link": full_link,
                    "date": date_display,
                    "source": "Resmî Gazete",
                    "description": "",
                }
            )
    return items


def fetch_previous_issue_links(repo, token):
    if not repo or not token:
        return set()
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw_bytes, _ = http_request(url, headers=headers)
        issues = json.loads(raw_bytes.decode("utf-8"))
        seen_links = set()
        url_pattern = re.compile(r"https?://[^\s\)\]>\"\'<>]+")
        for issue in issues:
            body = issue.get("body") or ""
            for found in url_pattern.findall(body):
                seen_links.add(found.rstrip(".,;"))
        return seen_links
    except Exception as exc:
        print(f"Previous issues could not be read: {exc}")
        return set()


def call_gemini(prompt, api_key, model_name):
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent"
    )
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")

    last_error = None
    for attempt in range(3):
        try:
            raw_bytes, _ = http_request(
                url, method="POST", headers=headers, data=payload, retries=0
            )
            data = json.loads(raw_bytes.decode("utf-8"))
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(part.get("text", "") for part in parts).strip()
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(20)
    raise last_error


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(text[start:])
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    match = re.search(r"\[[\s\S]*\]", text)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
    return None


def select_items_with_gemini(interests, items, api_key, model_name):
    numbered_lines = []
    for idx, item in enumerate(items, start=1):
        desc_part = f" | Açıklama: {item['description']}" if item["description"] else ""
        date_part = item["date"] or "Belirtilmemiş"
        numbered_lines.append(
            f"{idx}. Başlık: {item['title']} | Kaynak: {item['source']} | Tarih: {date_part}{desc_part}"
        )

    prompt = (
        "Sen bir günlük eğitim ve mevzuat bülteni editörüsün.\n"
        "Aşağıdaki ilgi alanları ve haber/duyuru listesini incele.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç. Tüm ilgi alanları toplamında en fazla 10 madde seçebilirsin.\n"
        "Listede olmayan madde numarası kesinlikle uydurma. İlgili madde yoksa o ilgi alanı için boş liste döndür.\n"
        'Yanıtı YALNIZCA şu JSON biçiminde ver: [{"ilgi_alani": "...", "maddeler": [numara, numara]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {interest}" for interest in interests)
        + "\n\nMaddeler:\n"
        + "\n".join(numbered_lines)
    )

    fallback = [
        {
            "ilgi_alani": interest,
            "maddeler": list(range(1, min(3, len(items)) + 1)),
        }
        for interest in interests
    ]

    try:
        response_text = call_gemini(prompt, api_key, model_name)
    except Exception as exc:
        print(f"Gemini selection failed: {exc}")
        return fallback

    parsed = extract_json_array(response_text)
    if parsed is None:
        return fallback

    selection_map = {interest: [] for interest in interests}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani", "")).strip()
        raw_nums = entry.get("maddeler", [])
        if interest_name in selection_map and isinstance(raw_nums, list):
            valid_nums = []
            for num in raw_nums:
                if isinstance(num, int) and 1 <= num <= len(items) and num not in valid_nums:
                    valid_nums.append(num)
                if len(valid_nums) >= 3:
                    break
            selection_map[interest_name] = valid_nums

    total_count = 0
    final_selections = []
    for interest in interests:
        chosen = []
        for num in selection_map[interest]:
            if total_count >= 10:
                break
            chosen.append(num)
            total_count += 1
        final_selections.append({"ilgi_alani": interest, "maddeler": chosen})

    return final_selections


def fetch_article_content(item):
    url = item["link"]
    fallback_text = item["description"] or item["title"]
    if url.lower().split("?")[0].endswith(".pdf"):
        return fallback_text
    try:
        raw_bytes, content_type = http_request(url)
        if "application/pdf" in content_type.lower():
            return fallback_text
        html_text = decode_bytes(raw_bytes, url)
        plain_text = strip_html(html_text)
        if plain_text:
            return plain_text[:1500]
        return fallback_text
    except Exception:
        return fallback_text


def summarize_with_gemini(selections, items, contents_by_idx, api_key, model_name):
    blocks = []
    for group in selections:
        interest = group["ilgi_alani"]
        nums = group["maddeler"]
        if not nums:
            blocks.append(f"İlgi alanı: {interest}\nSeçilen madde yok.")
            continue
        item_texts = []
        for num in nums:
            item = items[num - 1]
            content = contents_by_idx.get(num, item["description"] or item["title"])
            item_texts.append(
                f"- Başlık: {item['title']}\n"
                f"  Bağlantı: {item['link']}\n"
                f"  Kaynak: {item['source']}\n"
                f"  Tarih: {item['date'] or 'Belirtilmemiş'}\n"
                f"  Metin: {content}"
            )
        blocks.append(f"İlgi alanı: {interest}\n" + "\n".join(item_texts))

    prompt = (
        "Aşağıdaki seçilmiş maddeleri kullanarak Türkçe bir günlük bülten (Markdown) yaz.\n\n"
        "Kurallar:\n"
        "- Her ilgi alanı için tam olarak bir ara başlık kullan: ### <İlgi alanı>\n"
        "- Seçilen maddesi olmayan ilgi alanı için altına yalnızca: Bugün yeni bir şey yok.\n"
        "- Her maddeyi tam olarak şu biçimde yaz:\n"
        "  **[Başlık](bağlantı)** [Kaynak adı] · tarih\n"
        "  Altına 2-3 cümlelik Türkçe özet yaz; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- YALNIZCA verilen metinlere dayan, kesinlikle bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları harfi harfine aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n"
        "- Ekstra giriş veya kapanış cümlesi ekleme.\n\n"
        + "\n\n".join(blocks)
    )

    try:
        return call_gemini(prompt, api_key, model_name)
    except Exception as exc:
        lines = []
        for group in selections:
            lines.append(f"### {group['ilgi_alani']}")
            if not group["maddeler"]:
                lines.append("Bugün yeni bir şey yok.\n")
                continue
            for num in group["maddeler"]:
                item = items[num - 1]
                date_str = item["date"] or "Tarih yok"
                summary = item["description"] or item["title"]
                lines.append(
                    f"**[{item['title']}]({item['link']})** [{item['source']}] · {date_str}\n"
                    f"{summary}\n"
                )
        lines.append(f"\n*(Not: Gemini özet çağrısı başarısız oldu: {exc})*")
        return "\n".join(lines)


def create_github_issue(repo, token, title, body):
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = json.dumps({"title": title, "body": body, "assignees": [os.environ.get("GITHUB_REPOSITORY_OWNER", "")]}).encode("utf-8")
    http_request(url, method="POST", headers=headers, data=payload)


def main():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model_name = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()

    now_tr = datetime.datetime.now(TURKEY_TZ)
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_feeds = read_lines_file("kaynaklar.txt")

    all_items = []
    source_statuses = []

    # a) Resmî Gazete
    try:
        rg_items = fetch_resmi_gazete(now_tr)
        all_items.extend(rg_items)
        source_statuses.append(f"- Resmî Gazete: {len(rg_items)} madde")
    except Exception as exc:
        source_statuses.append(f"- Resmî Gazete: Hata ({exc})")

    # b) OGM duyuru ve haberleri
    ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        ogm_bytes, _ = http_request(ogm_url)
        ogm_items = parse_rss_items(ogm_bytes, "MEB OGM", 15)
        all_items.extend(ogm_items)
        source_statuses.append(f"- MEB OGM: {len(ogm_items)} madde")
    except Exception as exc:
        source_statuses.append(f"- MEB OGM: Hata ({exc})")

    # c) Google Haberler
    for interest in interests:
        encoded_q = urllib.parse.quote_plus(interest)
        gn_url = (
            f"https://news.google.com/rss/search?q={encoded_q}+when:1d"
            "&hl=tr&gl=TR&ceid=TR:tr"
        )
        try:
            gn_bytes, _ = http_request(gn_url)
            gn_items = parse_rss_items(gn_bytes, "Google Haberler", 5)
            all_items.extend(gn_items)
            source_statuses.append(
                f"- Google Haberler ({interest}): {len(gn_items)} madde"
            )
        except Exception as exc:
            source_statuses.append(f"- Google Haberler ({interest}): Hata ({exc})")

    # d) Ek RSS kaynakları
    for feed_url in extra_feeds:
        try:
            feed_bytes, _ = http_request(feed_url)
            domain = urllib.parse.urlparse(feed_url).netloc or feed_url
            feed_items = parse_rss_items(feed_bytes, domain, 10)
            all_items.extend(feed_items)
            source_statuses.append(f"- {feed_url}: {len(feed_items)} madde")
        except Exception as exc:
            source_statuses.append(f"- {feed_url}: Hata ({exc})")

    # Deduplicate by link and remove items already published in last 7 issues
    previous_links = fetch_previous_issue_links(github_repo, github_token)
    unique_items = []
    seen_links = set()
    for item in all_items:
        link = item["link"].strip()
        if not link or link in seen_links or link in previous_links:
            continue
        seen_links.add(link)
        unique_items.append(item)
        if len(unique_items) >= MAX_ITEMS_TOTAL:
            break

    if not interests:
        bulletin_body = "ilgi_alanlari.txt dosyası boş veya bulunamadı."
    elif not unique_items:
        bulletin_body = "\n".join(
            f"### {interest}\nBugün yeni bir şey yok.\n" for interest in interests
        )
    else:
        selections = select_items_with_gemini(
            interests, unique_items, api_key, model_name
        )
        time.sleep(5)

        selected_indices = []
        for group in selections:
            for num in group["maddeler"]:
                if num not in selected_indices:
                    selected_indices.append(num)

        if not selected_indices:
            bulletin_body = "\n".join(
                f"### {interest}\nBugün yeni bir şey yok.\n" for interest in interests
            )
        else:
            contents_by_idx = {}
            for num in selected_indices:
                contents_by_idx[num] = fetch_article_content(unique_items[num - 1])

            bulletin_body = summarize_with_gemini(
                selections, unique_items, contents_by_idx, api_key, model_name
            )

    status_section = "\n\n---\n### Kaynak durumu\n" + "\n".join(source_statuses)
    full_body = bulletin_body.strip() + status_section
    issue_title = f"Günlük bülten - {now_tr.strftime('%d.%m.%Y')}"

    if github_repo and github_token:
        create_github_issue(github_repo, github_token, issue_title, full_body)
    else:
        print(issue_title)
        print(full_body)


if __name__ == "__main__":
    main()
