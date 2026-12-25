"""日本語対応の正規化・トークン化・同義語展開（標準ライブラリのみ）。

SQLite FTS5 の unicode61 で日本語の2文字語（レジ・欠勤・遅刻・早番など）を
取りこぼさず検索でき、さらに音声認識の揺れ（ひらがな化・言い直し・方言）にも
強くするための前処理を提供する。
"""
from __future__ import annotations

import re
import unicodedata

# 音声入力や口語に含まれるフィラー・質問語尾
_FILLER_RE = re.compile(
    r"(えーっと|えっと|あのー|あの|うーん|ちょっと|すみません|教えて|教えてください|知りたい|"
    r"どうなる|どうしたら|何だっけ|なんだっけ|だっけ|やっけ|なんやけど|なんだけど|"
    r"ですか|ますか|かな|って|について|のこと|お願い|お願いします)"
)

# 音声認識のひらがな化・口語・言い換えを業務語に正規化するための辞書
# (トリガー表現, 追加する正規化語)
DOMAIN_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("れんきん", ("連勤", "連続勤務", "6日", "ルール")),
    ("連きん", ("連勤", "連続勤務", "6日", "ルール")),
    ("連勤", ("連続勤務", "6日", "勤務ルール")),
    ("連続勤務", ("連勤", "6日", "勤務ルール")),
    ("みせいねん", ("18歳未満", "22時", "深夜", "ルール")),
    ("18さいみまん", ("18歳未満", "22時", "深夜", "ルール")),
    ("18歳未満", ("未成年", "22時", "深夜", "勤務ルール")),
    ("未成年", ("18歳未満", "22時", "深夜")),
    ("ねつ", ("発熱", "体温", "37.5", "出勤停止", "体調チェック")),
    ("はつねつ", ("発熱", "体温", "37.5", "出勤停止", "体調チェック")),
    ("発熱", ("体温", "37.5", "出勤停止", "体調チェック")),
    ("体温", ("発熱", "37.5", "出勤停止", "体調チェック")),
    ("たいおん", ("体温", "発熱", "37.5", "出勤停止", "体調チェック")),
    ("たいちょう", ("体調チェック", "出勤停止", "発熱", "体温")),
    ("体調不良", ("体調チェック", "出勤停止", "発熱", "体温")),
    ("だこく", ("打刻", "勤怠", "顔認証", "暗証番号")),
    ("かおにんしょう", ("顔認証", "打刻", "暗証番号")),
    ("あんしょうばんごう", ("暗証番号", "打刻", "顔認証")),
    ("ちこく", ("遅刻", "欠勤", "打刻")),
    ("けっきん", ("欠勤", "代わりの人", "打刻なし")),
    ("やすみ", ("希望休", "勤務不可", "欠勤")),
    ("きぼうきゅう", ("希望休", "勤務ルール")),
    ("こむ", ("混雑", "応援", "会計", "ピーク")),
    ("こみあい", ("混雑", "応援", "会計")),
    ("こんざつ", ("混雑", "応援", "会計", "1.5倍")),
    ("混雑", ("応援", "会計", "1.5倍", "必要人数")),
    ("おうえん", ("応援", "混雑", "必要人数", "候補")),
    ("応援", ("混雑", "必要人数", "候補")),
    ("ねびき", ("値引き", "総菜", "20時", "割引")),
    ("わりびき", ("値引き", "総菜", "20時", "割引")),
    ("値引き", ("総菜", "20時", "閉店前")),
    ("からあげ", ("唐揚げ弁当", "総菜")),
    ("から揚げ", ("唐揚げ弁当", "総菜")),
    ("まくのうち", ("幕の内弁当", "総菜")),
    ("えほうまき", ("恵方巻", "季節商品", "節分")),
    ("恵方巻", ("季節商品", "2月", "節分")),
    ("としこしそば", ("年越しそば", "季節商品", "年末")),
    ("年越しそば", ("季節商品", "年末", "12月")),
    ("おせち", ("おせち（小）", "季節商品", "年末")),
    ("うなぎ", ("うなぎ蒲焼", "季節商品", "7月")),
    ("ウナギ", ("うなぎ蒲焼", "季節商品", "7月")),
    ("れじ", ("レジ", "会計")),
    ("しなだし", ("品出し", "業務")),
    ("そうざい", ("総菜", "弁当")),
    ("せいにく", ("精肉・鮮魚", "精肉")),
    ("せんぎょ", ("精肉・鮮魚", "鮮魚")),
    ("はやばん", ("早番", "08:30", "シフトパターン")),
    ("なかばん", ("中番", "11:00", "シフトパターン")),
    ("おそばん", ("遅番", "15:30", "シフトパターン")),
    ("しゅうじょうげん", ("週上限", "勤務時間", "ルール")),
    ("きゅうけい", ("休憩", "45分", "勤務ルール")),
    ("るーる", ("ルール", "規定", "勤務ルール")),
    ("きまり", ("ルール", "規定", "勤務ルール")),
    ("規定", ("ルール", "決まり")),
    ("しゅうせい", ("修正", "打刻修正", "理由", "履歴")),
    ("ほぞん", ("保存", "5年", "履歴")),
    ("ねんまつ", ("年末", "12月", "繁忙期", "年越しそば", "おせち")),
    ("おぼん", ("お盆", "8月", "繁忙期")),
)

_FULL_DATE_RE = re.compile(r"(\d{4})[年/\-.](\d{1,2})[月/\-.](\d{1,2})日?")
_YM_RE = re.compile(r"(\d{4})年(\d{1,2})月")
_MD_RE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})日")
_TOKEN_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}|"
    r"\d{4}-\d{2}|"
    r"\d{2}-\d{2}|"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*|"
    r"[一-龥々ヶ]+|"
    r"[ァ-ヴー]+|"
    r"[ぁ-んー]+"
)
_CJK_KATA_RE = re.compile(r"[一-龥々ヶァ-ヴー]{2,}")
_KANA_STOPWORDS = frozenset({
    "の", "に", "は", "を", "が", "と", "で", "も", "へ", "や", "か", "な", "ね", "よ", "わ",
    "て", "た", "だ", "し", "り", "す", "る", "い", "う", "ん", "から", "まで", "より", "ほど",
    "ある", "いる", "する", "なる", "れる", "られる", "せる", "ない", "こと", "もの", "ため",
    "これ", "それ", "あれ", "どれ", "ここ", "そこ", "いつ", "どこ", "だれ", "なに", "なん",
    "とき", "ばあい", "場合", "以上", "以下", "未満", "など", "また", "および", "または",
})


def normalize_text(text: str) -> str:
    """NFKC 正規化・日付表記の統一・小文字化を行う。"""
    s = unicodedata.normalize("NFKC", text or "").strip()
    s = _FULL_DATE_RE.sub(lambda m: f"{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}", s)
    s = _YM_RE.sub(lambda m: f"{int(m[1]):04d}-{int(m[2]):02d}", s)
    s = _MD_RE.sub(lambda m: f"{int(m[1]):02d}-{int(m[2]):02d}", s)
    return s.lower()


def to_katakana(text: str) -> str:
    """ひらがなをカタカナに揃える（音声認識の表記ゆれ吸収用）。"""
    out = []
    for ch in text:
        code = ord(ch)
        if 0x3041 <= code <= 0x3096:
            out.append(chr(code + 0x60))
        else:
            out.append(ch)
    return "".join(out)


def extract_dates(text: str) -> list[str]:
    """テキストに含まれる YYYY-MM-DD / YYYY-MM / MM-DD を抽出する。"""
    norm = normalize_text(text)
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", norm)
    if dates:
        return list(dict.fromkeys(dates))
    ym = re.findall(r"\b\d{4}-\d{2}\b", norm)
    if ym:
        return list(dict.fromkeys(ym))
    md = re.findall(r"\b\d{2}-\d{2}\b", norm)
    return list(dict.fromkeys(md))


def expand_synonyms(norm_text: str) -> list[str]:
    """口語・ひらがな・業務語の同義語トークンを展開する。"""
    extra: list[str] = []
    kata = to_katakana(norm_text)
    for trigger, expansions in DOMAIN_SYNONYMS:
        t_norm = trigger.lower()
        if t_norm in norm_text or to_katakana(t_norm) in kata:
            extra.extend(expansions)
    return extra


def char_ngrams(text: str, ns: tuple[int, ...] = (2, 3)) -> list[str]:
    """漢字・カタカナ連続部分から文字 n-gram を生成する。"""
    grams: list[str] = []
    for seg in _CJK_KATA_RE.findall(text):
        length = len(seg)
        for n in ns:
            if length >= n:
                for i in range(length - n + 1):
                    grams.append(seg[i : i + n])
    return grams


def tokenize_for_index(text: str) -> list[str]:
    """インデックス登録用：語トークン＋漢字/カナ n-gram＋日付を返す。"""
    norm = normalize_text(text)
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(norm):
        if tok in _KANA_STOPWORDS:
            continue
        if len(tok) == 1 and not ("\u4e00" <= tok <= "\u9fff"):
            continue
        tokens.append(tok)
        # YYYY-MM-DD には YYYY-MM と MM-DD も添えて部分日付検索に対応
        if len(tok) == 10 and tok[4] == "-" and tok[7] == "-":
            tokens.append(tok[:7])
            tokens.append(tok[5:])
    tokens.extend(char_ngrams(norm, (2, 3)))
    return tokens


def tokenize_for_query(query: str) -> tuple[list[str], list[str]]:
    """検索クエリ用：(基本語トークン, 同義語・n-gram含む拡張トークン) を返す。"""
    norm = normalize_text(query)
    cleaned = _FILLER_RE.sub(" ", norm)
    base: list[str] = []
    for tok in _TOKEN_RE.findall(cleaned):
        if tok in _KANA_STOPWORDS:
            continue
        if len(tok) == 1 and not ("\u4e00" <= tok <= "\u9fff"):
            continue
        base.append(tok)

    base.extend(char_ngrams(cleaned, (2, 3)))
    expanded = list(base)
    for syn in expand_synonyms(norm):
        s_norm = normalize_text(syn)
        expanded.append(s_norm)
        expanded.extend(char_ngrams(s_norm, (2, 3)))

    # 順序保持の重複除去
    base_uniq = list(dict.fromkeys(base))
    exp_uniq = list(dict.fromkeys(expanded))
    return base_uniq, exp_uniq


def fts_text(text: str) -> str:
    """FTS5 カラムに格納するスペース区切りトークン列を作る。"""
    return " ".join(tokenize_for_index(text))
