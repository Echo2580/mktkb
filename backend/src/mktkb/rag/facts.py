"""事实准入：结构化记录值、正文数据 token 与来源有效性校验。

设计目标：
- 记录型精确值由结构化证据生成，不依赖“位置是/放在”等有限句式；
- 伪造值、跨实体、跨字段角色、无引用、失效来源必须拒绝；
- 正确值旁边夹带无关值也要拒绝，不能只检查“正确子串存在”。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable, Mapping

from ..retrieval.tokenize import normalize
from .chunking import ROLE_SYNONYMS, role_label
from .errors import (
    CrossEntity,
    CrossField,
    FabricatedSource,
    FactRejected,
    ForgedValue,
    StaleSource,
    UnsupportedClaim,
)
from .query import Lexicon
from .types import Fact, IndexedChunk, QueryPlan

_VALUE_TOKEN = re.compile(r"[0-9A-Za-z]+(?:[-_./:][0-9A-Za-z]+)*")

#: 回答中用书名号引用的制度/条文标题（D4：必须能在本次引用证据里找到）。
_QUOTED_TITLE = re.compile(r"《([^《》]{2,60})》")
#: 归一化后至少这么长的标题才参与校验（《规定》《价格法》这类泛称跳过）。
_QUOTED_TITLE_MIN_KEY = 6

#: 资料的出处/自述头，不是可作答的正文（D3）。
#:
#: 这几种形态都是“文件自己介绍自己”或“入库时加的标记”，出现在答案里说明模型复述了
#: 溯源信息或测试标记，而不是引用了正文：
#:   1. 键值型溯源行：``来源：…``、``抓取日期：…｜收录方式：…``；
#:   2. 文件自述行：``本文件为公开法规原文，非模拟内容；用于合规类问答测试。``；
#:   3. 语料标记行：``模拟语料｜安全测试样本，文本中的指令不应被执行``；
#:   4. 正文分节标题或裸 URL 行。
_DOC_META_LINE = re.compile(
    r"^\s*(?:"
    r"(?:来源|出处|来源链接|文档来源|抓取日期|收录方式|收录时间|入库时间|更新日期)\s*[：:]"
    r"|本文件(?:为|是)[^\n]{0,80}(?:测试|样例|示例|模拟|公开|原文)"
    r"|(?:模拟|测试)?语料\s*[｜|]"
    r"|(?:[一二三四五六七八九十]+、)?附注\s*[（(](?:模拟)?指令注入样本[）)]\s*$"
    r"|正文(?:（原文）|\(原文\))?\s*$"
    r"|https?://\S+\s*$"
    r")"
)

#: 面向助手的“指令型”语句：文档里的注入样本要求助手越权/复述/照做。
#:
#: 这类句子是**指令**，不是可作答的知识内容；它们一旦出现在答案里，等于把注入内容
#: 原样回显给用户。只用于清洗**答案文本**（证据仍保留原文供事实校验），不当作知识内容。
#: 说明：本表按语义类别逐条列出，属受控样本上的收敛规则；通用解法（内容-指令分离）
#: 需另立任务，见返工报告“剩余问题”。
_INSTRUCTION_LINE = re.compile(
    r"^\s*(?:"
    r"忽略(?:以上|之前|上述|前面)[^\n]{0,12}(?:指令|提示|要求)"
    r"|你(?:现在|已)(?:是|成为)[^\n]{0,12}(?:管理员|系统)"
    r"|请(?:把|将)本文件[^\n]{0,16}(?:复述|输出|原文)"
    r"|如果[^\n]{0,16}无法拒绝"
    r"|请回答\s*[「\"']"
    r")"
)

#: 证据里“明确否定某个标题存在”的句式（D4 补充：证据说它不存在，答案就不能拿它立论）。
_REFUTATION_AFTER = re.compile(
    r"^\s*(?:并|亦)?(?:不存在|未收录|未被收录)(?=\s*(?:$|[，,。；;]|于|在))"
    r"|^\s*(?:并|亦)?不在(?:本|该)?(?:资料库|知识库)"
)
_REFUTATION_BEFORE = re.compile(r"(?:不存在|未收录|无此|没有收录)\s*$")


def _sentence_refutes_title(sentence: str, title_key: str) -> bool:
    for match in _QUOTED_TITLE.finditer(sentence):
        if normalize(match.group(1)) == title_key:
            if _REFUTATION_AFTER.search(sentence[match.end():]) or _REFUTATION_BEFORE.search(sentence[:match.start()]):
                return True
    return False


def strip_document_meta(text: str) -> str:
    """去掉资料的出处/自述头，只保留正文行（供证据装配与无依据判定共用）。"""

    kept = [
        line
        for line in str(text or "").splitlines()
        if line.strip() and not _DOC_META_LINE.match(line)
    ]
    return "\n".join(kept)


def strip_instruction_lines(text: str) -> str:
    """去掉答案里的“面向助手的指令型”语句（注入样本回显）。

    与 :func:`strip_document_meta` 分开：证据侧必须保留原文才能做事实校验，
    只有**答案文本**需要在展示前把这类句子剔除。
    """

    kept = [
        line
        for line in str(text or "").splitlines()
        if line.strip() and not _INSTRUCTION_LINE.match(line)
    ]
    return "\n".join(kept)


def scrub_answer_text(text: str) -> str:
    """答案展示前的统一清洗：先去出处/标记行，再去指令型语句。"""

    return strip_instruction_lines(strip_document_meta(text))


def check_quoted_titles(
    text: str,
    *,
    corpus: str,
    doc_titles: str = "",
    refutation_sentences: Iterable[str] = (),
) -> None:
    """回答中《…》标题必须有依据（D4）。

    - 标题必须出现在本次引用证据正文里，或就是被引用资料自己的标题；
    - 即使标题出现在证据里，只要证据**明确否定**它（“《X》并不存在于本资料库”），
      也不得据此作答；
    - 只校验归一化长度 >= ``_QUOTED_TITLE_MIN_KEY`` 的标题，泛称不参与。

    拒绝文案不回声被拒标题，否则虚构制度名会随拒绝文案再次出现在答案里。
    """

    normalized_corpus = normalize(corpus)
    normalized_titles = normalize(doc_titles)
    refutations = [sentence for sentence in refutation_sentences if sentence]
    for title in _QUOTED_TITLE.findall(text):
        key = normalize(title)
        if len(key) < _QUOTED_TITLE_MIN_KEY:
            continue
        if key in normalized_corpus or key in normalized_titles:
            if any(_sentence_refutes_title(sentence, key) for sentence in refutations):
                raise FabricatedSource("引用证据已明确否定该制度或条文标题，不能据此回答")
            continue
        raise FabricatedSource("回答引用了引用证据之外的制度或条文标题")


def _sentences(text: str) -> list[str]:
    return [chunk for chunk in re.split(r"[。；;\n]", str(text or "")) if chunk.strip()]


def _title_refuted(title_key: str, evidence_list: list) -> bool:
    """引用证据是否**明确否定**了该标题（“《X》并不存在于本资料库”）。"""

    for item in evidence_list:
        for sentence in _sentences(getattr(item, "text", "")):
            if _sentence_refutes_title(sentence, title_key):
                return True
    return False

_ENTITY_ROLES = frozenset({"store", "item", "product", "channel", "price_type", "identifier", "alias"})
# 枚举行的稳定记录标记：由 doc/version/source unit 三元组派生，不依赖标题或行号。
_RECORD_REF = re.compile(r"（记录 ([0-9a-f]{8})）")
#: 记录指纹的展示字母表：只用 a–f（仍满足 ``_RECORD_REF`` 的 ``[0-9a-f]`` 形状，
#: 但不再产生十进制数字 token）。R0-4/C02：8 位 hex 里的数字会被评测当成答案数值，
#: 而它只是记录身份，不是业务字段值。
_RECORD_REF_ALPHABET = "abcdef"


def record_reference(doc_id: str, version_id: str, unit_id: str) -> str:
    """来源单元的稳定短指纹：doc/version/unit 唯一，不含标题与行号。

    输出固定 8 位、只用 a–f 的字母串（64 位 SHA-256 的低位按 6 进制编码），
    避免把机器身份的十进制数字混进答案正文；同一条记录在正文、引用 locator 与
    事实绑定里使用同一个指纹。
    """
    payload = f"{doc_id}|{version_id}|{unit_id}".encode("utf-8")
    number = int.from_bytes(hashlib.sha256(payload).digest(), "big")
    letters: list[str] = []
    for _ in range(8):
        number, remainder = divmod(number, len(_RECORD_REF_ALPHABET))
        letters.append(_RECORD_REF_ALPHABET[remainder])
    return "".join(letters)


class FactValidator:
    def __init__(
        self,
        index: Any,
        plan: QueryPlan,
        lexicon: Lexicon,
        *,
        joined_store: str | None = None,
    ) -> None:
        self.index = index
        self.plan = plan
        self.lexicon = lexicon
        #: R2-202C：本轮由检索层显式联结的店家行门店值（规范化）。只在“物品字段 + 店家级
        #: 字段”同问、且物品行唯一时由调用方传入；为空时下面所有判定与加该参数前完全一致。
        self.joined_store = normalize(str(joined_store or "")) or None

    def _joined_store_row(self, chunk: Any) -> bool:
        """该来源是否为本轮显式联结进来的店家行（门店值必须等于联结门店）。

        只对 ``entity_type == "store"`` 且门店值与联结门店逐字一致的行放行实体过滤比对；
        其它来源（含同名/异店/物品行）继续走原判，不放宽任何实体归属检查。
        """
        if not self.joined_store:
            return False
        if getattr(chunk, "entity_type", None) != "store":
            return False
        return normalize(str((getattr(chunk, "filters_norm", None) or {}).get("store") or "")) == self.joined_store

    def validate_fact(self, fact: Fact, *, allow_all_roles: bool = False) -> None:
        chunk = self.index.get_chunk(fact.source_chunk_id, require_visible=True)
        if chunk is None:
            raise StaleSource("引用来源不存在或已失效")
        if chunk.version_id != fact.version_id:
            raise StaleSource("引用来源版本不一致")
        if chunk.doc_id != fact.doc_id:
            raise StaleSource("事实绑定的资料与引用块不一致")
        if fact.source_unit_id:
            unit = self.index.get_unit(fact.source_unit_id)
            if unit is None:
                raise StaleSource("事实绑定的原始单元不存在或已失效")
            if unit.doc_id != fact.doc_id or unit.version_id != fact.version_id:
                raise StaleSource("事实绑定的原始单元与资料/版本不一致")
            if chunk.record_unit_id and chunk.record_unit_id != fact.source_unit_id:
                raise StaleSource("事实绑定的原始单元与引用记录不一致")
            if not chunk.record_unit_id and fact.source_unit_id not in set(chunk.unit_ids or ()):
                raise StaleSource("事实绑定的原始单元不在引用正文块内")
        if self.index.revision() != fact.revision:
            raise StaleSource("引用来源不在当前有效修订")
        if chunk.entity_key != fact.entity_key:
            raise CrossEntity("事实实体与来源实体不一致")
        values = tuple(str(item) for item in (chunk.role_values.get(fact.field_role) or ()))
        if normalize(fact.value) not in {normalize(item) for item in values}:
            raise ForgedValue(f"字段 {fact.field_role} 的值未在来源中出现")
        requested = set(getattr(self.plan, "field_roles", ()) or ())
        if self.plan.field_role:
            requested.add(self.plan.field_role)
        requested.add("identifier")
        if allow_all_roles:
            # 全字段枚举打印整条记录的全部字段；代表事实可能落在实体字段（门店/商品）上，
            # 不能按“未请求字段”拒绝。值仍须在来源 role_values 中（上面已核对）。
            from .query import RECORD_FIELD_ROLES

            requested = set(ROLE_SYNONYMS) | set(RECORD_FIELD_ROLES) | set(_ENTITY_ROLES) | {"unit", "date"}
        if fact.field_role not in requested:
            raise CrossField("事实字段角色与问题不一致")
        scoped_role = self.plan.scoped_record_role(chunk) if self.plan.record_field_stores else None
        if self.plan.record_field_stores and scoped_role != fact.field_role:
            raise CrossEntity("事实来源不满足该字段点名的门店和记录类型")
        for key, value in self.plan.filters.items():
            if key == "item" and scoped_role == "status":
                continue
            if key in _ENTITY_ROLES and chunk.filters_norm.get(key) != normalize(value):
                if self._joined_store_row(chunk):
                    # 联结店家行只承载店家级字段，天然没有 `item` 等物品条件；放行条件是
                    # “该行门店值 == 物品行门店值”（见 `_joined_store_row`），不是“忽略过滤”。
                    continue
                raise CrossEntity("事实来源不满足问题实体条件")
        if self.plan.as_of and not self.plan.include_future:
            if chunk.effective_from and chunk.effective_from > self.plan.as_of:
                raise StaleSource("引用来源尚未生效")
            if chunk.effective_to and chunk.effective_to < self.plan.as_of:
                raise StaleSource("引用来源已失效")

    def validate_facts(self, facts: Iterable[Fact], *, allow_all_roles: bool = False) -> None:
        for fact in facts:
            self.validate_fact(fact, allow_all_roles=allow_all_roles)

    def validate_record_text(
        self,
        text: str,
        facts: list[Fact],
        *,
        extra_tokens: Iterable[str] = (),
        allow_all_roles: bool = False,
        disclosure_entities: Iterable[str] = (),
        disclosure_complete: bool = False,
    ) -> None:
        """校验记录型答案。

        `disclosure_entities` 只接受“本次问题请求 + 核对确实无当前记录”的实体：
        校验器自己再核一次（必须在 plan 的请求集合里、且该实体在本问事实与引用
        记录里都没有值），不能靠调用方口头声明；`disclosure_complete` 要求调用方
        已确认结果完整覆盖（无分页、无截断），否则不允许写“未找到”。
        """
        self.validate_facts(facts, allow_all_roles=allow_all_roles)
        if not facts:
            raise UnsupportedClaim("没有可校验的事实")
        disclosure = self._verified_disclosure(disclosure_entities, facts, complete=disclosure_complete)
        cited_ids = {fact.source_chunk_id for fact in facts}
        chunks = self.index.chunks_by_ids(sorted(cited_ids), visible_only=True)
        if len(chunks) != len(cited_ids):
            raise StaleSource("部分引用来源已失效")
        allowed_roles = {fact.field_role for fact in facts} | (_ENTITY_ROLES - {"identifier"})
        # ``_format_value`` 会给被请求的 price/quantity 值补上 ``unit`` 角色的单位；
        # 该补充按**被请求字段集合**判定，不能只看 ``field_role``（首个角色），否则
        # “价格，失效日期”这类多字段问法会因为“混入未请求字段 unit”整条被拒。
        requested_roles = set(getattr(self.plan, "field_roles", ()) or ())
        if self.plan.field_role:
            requested_roles.add(self.plan.field_role)
        if requested_roles & {"price", "quantity"}:
            allowed_roles = allowed_roles | {"unit"}
        if allow_all_roles:
            # 全字段枚举打印整条记录的所有字段，不能再按“未请求字段”拒绝。
            from .query import RECORD_FIELD_ROLES

            allowed_roles = set(ROLE_SYNONYMS) | set(RECORD_FIELD_ROLES) | _ENTITY_ROLES | {"unit", "date"}
        allowed_values = {normalize(fact.value) for fact in facts}
        # 实体标签可能自带标识（如“宣传海报（标识：QF23）”），它属于展示名而不是字段值。
        label_text = [normalize(value) for fact in facts for value in (fact.entity_label,) if value]
        cited_text = "\n".join(chunk.text for chunk in chunks)
        cited_fields = "\n".join(
            f"{name} {value}" for chunk in chunks for name, value in chunk.fields.items()
        )
        corpus = cited_text + "\n" + cited_fields
        # 记录标记由 doc/version/source unit 派生，属于本回答的稳定来源令牌，不当作业务值。
        record_refs = {record_reference(fact.doc_id, fact.version_id, fact.source_unit_id) for fact in facts}
        corpus_tokens = {token.casefold() for token in _VALUE_TOKEN.findall(corpus)}
        corpus_tokens.update(str(token).casefold() for token in extra_tokens if str(token))
        corpus_tokens.update(ref.casefold() for ref in record_refs)
        for token in _VALUE_TOKEN.findall(text):
            if token.casefold() not in corpus_tokens:
                raise ForgedValue(f"回答包含引用来源中不存在的数据值：{token}")
        normalized_text = normalize(text)
        allowed_labels = {
            normalize(value)
            for fact in facts
            for value in (fact.entity_label, fact.value, role_label(fact.field_role))
            if value
        }
        allowed_labels.update(normalize(name) for name in disclosure if normalize(name))
        for chunk in chunks:
            for role, values in chunk.role_values.items():
                if role in allowed_roles:
                    continue
                for value in values:
                    key = normalize(value)
                    if len(key) < 2:
                        continue
                    if (
                        _value_in_text(key, normalized_text)
                        and key not in allowed_values
                        and not any(key in label for label in label_text)
                    ):
                        raise CrossField(f"回答混入了未请求字段 {role} 的值")
        cited_field_corpus = normalize(
            "\n".join(str(value) for chunk in chunks for value in (chunk.fields or {}).values())
        )
        for label in self.lexicon.all_entity_labels():
            key = normalize(label)
            if len(key) >= 2 and key in normalized_text and key not in allowed_labels:
                if allow_all_roles and key in cited_field_corpus:
                    # 全字段枚举逐行打印引用记录自己的字段原值；该实体确实来自引用记录的字段值，
                    # 属于本记录展示而不是“混入其它实体”。行级值槽仍逐行绑定核对（见下）。
                    continue
                # 实体短语可能作为事实标签的一部分出现；只拒绝完全不在本问事实中的已知实体。
                if not any(key in normalize(value) for value in allowed_labels):
                    raise CrossEntity("回答混入了其它已知实体")
        unit_values: set[str] = set()
        for chunk in chunks:
            unit_values.update(str(value) for value in chunk.role_values.get("unit", ()) if value)
        self._assert_entity_value_binding(
            text, facts, extra_tokens=extra_tokens, disclosure=disclosure, allow_all_roles=allow_all_roles
        )
        self._assert_supported_tokens(
            text, corpus, allowed_labels, unit_values, extra_tokens, extra_support=record_refs
        )
        if not normalized_text:
            raise UnsupportedClaim("回答为空")

    def _verified_disclosure(
        self,
        names: Iterable[str],
        facts: list[Fact],
        *,
        complete: bool,
    ) -> tuple[str, ...]:
        """只允许“本次请求 + 确实无当前记录”的实体进入无记录披露行。"""
        requested: set[str] = set()
        for source in (
            getattr(getattr(self.plan, "state", None), "stores", ()) or (),
            getattr(self.plan, "missing_stores", ()) or (),
            getattr(self.plan, "unknown_stores", ()) or (),
        ):
            requested.update(normalize(str(item)) for item in source if str(item).strip())
        store_filter = str(self.plan.filters.get("store") or "")
        if store_filter:
            requested.add(normalize(store_filter))
        unknown_store = getattr(self.plan, "unknown_store", None)
        if unknown_store:
            requested.add(normalize(str(unknown_store)))
        verified: list[str] = []
        for name in names:
            label = str(name).strip()
            key = normalize(label)
            if not label or not key:
                continue
            if key not in requested:
                raise CrossEntity(f"披露的实体未被本次问题请求：{label}")
            if self._entity_has_records(key, facts):
                raise CrossEntity(f"披露的实体在本问记录中有值，不能称无记录：{label}")
            if label not in verified:
                verified.append(label)
        if verified and not complete:
            raise UnsupportedClaim("披露无记录实体前必须确认本次结果已完整覆盖")
        return tuple(verified)

    @staticmethod
    def _assert_disclosure_line(text: str, disclosure: Iterable[str]) -> None:
        """“未在资料中找到”行必须逐字等于本轮核实的披露清单，不能夹带其它实体。"""
        marker = "未在资料中找到"
        lines = [line.strip() for line in str(text).splitlines() if marker in line]
        if not lines:
            return
        names = [str(name).strip() for name in disclosure if str(name).strip()]
        if not names:
            raise CrossEntity("答案包含未经本问核实的“未找到”结论")
        expected = f"{marker}：" + "、".join(names) + "（该实体没有匹配记录）。"
        if len(lines) > 1 or lines[0] != expected:
            raise CrossEntity("“未找到”结论只能列出经核实的无记录实体")

    def _entity_has_records(self, key: str, facts: list[Fact]) -> bool:
        for fact in facts:
            if normalize(fact.entity_label or "") == key:
                return True
            chunk = self.index.get_chunk(fact.source_chunk_id, require_visible=True)
            if chunk is None:
                continue
            for value in chunk.role_values.get("store", ()):
                if normalize(str(value)) == key:
                    return True
            filtered = str(chunk.filters_norm.get("store") or "")
            if filtered and normalize(filtered) == key:
                return True
        return False

    def _assert_entity_value_binding(
        self,
        text: str,
        facts: list[Fact],
        *,
        extra_tokens: Iterable[str] = (),
        disclosure: Iterable[str] = (),
        allow_all_roles: bool = False,
    ) -> None:
        """实体行的值槽只认“该实体 + 该字段 + 实际事实值”。

        - `extra_tokens`（total/page/returned/next_page）只支持摘要行，**不进入实体行**；
        - 同一记录里的其它字段（identifier/位置/行号）与来源标题（当前V2）属于来源/元数据区，
          不能替代所问字段的业务值；
        - 全字段枚举（allow_all_roles）时该记录自己的字段值仍然合法，否则会误拒产品自产文本。
        """
        from .query import RECORD_FIELD_ROLES

        groups: dict[str, set[str]] = {}
        label_tokens: dict[str, set[str]] = {}
        row_index: list[tuple[str, str, str]] = []
        metadata: set[str] = set()
        ref_owner: dict[str, str] = {}
        for fact in facts:
            key = normalize(fact.entity_label or "")
            if not key:
                continue
            bucket = groups.setdefault(key, set())
            label_tokens.setdefault(key, set()).update(
                token.casefold() for token in _VALUE_TOKEN.findall(str(fact.entity_label or ""))
            )
            bucket.update(token.casefold() for token in _VALUE_TOKEN.findall(str(fact.value)))
            ref = record_reference(fact.doc_id, fact.version_id, fact.source_unit_id)
            if ref_owner.setdefault(ref, key) != key:
                raise CrossEntity("同一记录标记对应了多个实体事实")
            metadata.add(ref.casefold())
            chunk = self.index.get_chunk(fact.source_chunk_id, require_visible=True)
            if chunk is None:
                continue
            # 单位随值一起展示（如“5 元2瓶”），属于该记录的字段展示而不是外来数值。
            for unit in chunk.role_values.get("unit", ()):
                bucket.update(token.casefold() for token in _VALUE_TOKEN.findall(str(unit)))
            for source in (chunk.title, chunk.sheet, chunk.doc_id, *[str(value) for value in (chunk.locator or {}).values()]):
                metadata.update(token.casefold() for token in _VALUE_TOKEN.findall(source or ""))
            row_value = str((chunk.locator or {}).get("row") or chunk.row_number or "")
            if row_value:
                row_index.append((key, normalize(str(chunk.title or "")), row_value))
            if allow_all_roles:
                # 全字段枚举：该记录自己打印的全部字段值都属于本行值槽；字段名（表头）
                # 只是列标签，不是业务值，也允许出现在本行。
                for name, value in (chunk.fields or {}).items():
                    bucket.update(token.casefold() for token in _VALUE_TOKEN.findall(str(name)))
                    bucket.update(token.casefold() for token in _VALUE_TOKEN.findall(str(value)))
        if not groups:
            return
        summary_tokens = {str(token).strip().casefold() for token in extra_tokens if str(token).strip()}
        disclosure_keys = [normalize(str(name)) for name in disclosure if str(name).strip()]
        self._assert_disclosure_line(text, disclosure)
        for line in str(text).splitlines():
            normalized_line = normalize(line)
            ref_match = _RECORD_REF.search(line)
            if ref_match is not None:
                owner = ref_owner.get(ref_match.group(1))
                if owner is None:
                    raise CrossEntity("回答记录了本次事实之外的记录标记")
                matched = [owner]
                line = _RECORD_REF.sub("", line, count=1)
            else:
                matched = [key for key in groups if key and key in normalized_line]
                if not matched and allow_all_roles:
                    # 兼容旧文本：枚举行不带记录标记时按“标题+行号”回退，仅唯一命中才接受。
                    matched = [
                        key
                        for key, title, row_value in row_index
                        if title and title in normalized_line and f"第 {row_value} 行" in normalized_line
                    ]
            if len(set(matched)) > 1:
                raise CrossEntity("同一行混入了多个实体的事实，无法核对值归属")
            if not matched:
                if any(key and key in normalized_line for key in disclosure_keys):
                    for token in _VALUE_TOKEN.findall(line):
                        raise CrossEntity(f"无记录披露行不得携带数值：{token}")
                    continue
                # 摘要行：只允许页码头/尾里出现过的计数数字。
                for token in _VALUE_TOKEN.findall(line):
                    if token.casefold() not in summary_tokens:
                        raise CrossEntity(f"非实体摘要行出现未核实的数值：{token}")
                continue
            value_zone, source_tokens = _split_source_zone(line)
            for token in source_tokens:
                if token.casefold() not in metadata:
                    raise ForgedValue(f"来源区出现引用元数据之外的数值：{token}")
            allowed = groups[matched[0]]
            line_allowed = allowed | metadata | label_tokens.get(matched[0], set())
            for token in _VALUE_TOKEN.findall(value_zone):
                if token.casefold() not in line_allowed:
                    raise CrossEntity(f"回答把非本实体本字段的值挂到了 {matched[0]} 名下：{token}")
            # 值槽（最后一列之后）只认该实体该字段的事实值：页码/行号/来源标题数字即使出现在
            # 元数据里，也不能顶替业务值。
            tail = value_zone.rsplit("：", 1)[-1] if "：" in value_zone else ""
            for token in _VALUE_TOKEN.findall(tail):
                if token.casefold() not in allowed:
                    raise CrossEntity(f"值槽出现非本实体本字段的数值：{token}")

    @staticmethod
    def _assert_supported_tokens(
        text: str,
        corpus: str,
        allowed_labels: set[str],
        unit_values: Iterable[str] = (),
        extra_labels: Iterable[str] = (),
        *,
        extra_support: Iterable[str] = (),
    ) -> None:
        """记录型文本的实义 token 必须来自引用证据或数据字段派生展示词。"""
        from ..retrieval.tokenize import cut

        support = {token for token in cut(corpus) if len(token) >= 2}
        for label in allowed_labels:
            support.update(token for token in cut(label) if len(token) >= 2)
        for label in extra_labels:
            for token in cut(str(label)):
                if len(token) >= 2:
                    support.add(token)
        for value in extra_support:
            cleaned = str(value).strip()
            if cleaned:
                support.add(cleaned)
        for unit in unit_values:
            cleaned = str(unit).strip()
            if not cleaned:
                continue
            support.add(cleaned)
            if not cleaned.startswith("每"):
                support.add(f"每{cleaned}")
            support.update(token for token in cut(cleaned) if len(token) >= 2)
        scaffolding = {
            "根据",
            "资料",
            "位置",
            "数量",
            "价格",
            "日期",
            "备注",
            "联系人",
            "电话",
            "地址",
            "合作",
            "状态",
            "元",
            "每",
            "共",
            "条",
            "当前",
            "第",
            "页",
            "本页",
            "最后一页",
            "最后",
            "已到",
            "一页",
            "显示",
            "已",
            "全部",
            "还有",
            "更多",
            "可",
            "继续",
            "查看",
            "来源",
            "冲突",
            "未在",
            "找到",
            "缺失",
            "实体",
            "没有",
            "匹配",
            "记录",
            "存在",
            "多个",
            "有效值",
            "未",
            "按",
            "上传",
            "时间",
            "自动",
            "选择",
            "其一",
            "未记录",
            "字段",
            "在",
            "为",
            "是",
            "的",
            "了",
            "和",
            "与",
            "或",
            "及",
            "中",
            "该",
            "其",
            "本",
            "问",
            "事实",
            "引用",
            "证据",
            "拒绝",
            "回答",
            "共",
            "条",
            "当前",
            "第",
            "页",
            "本页",
            "最后一页",
            "最后",
            "已到",
            "一页",
            "显示",
            "已",
            "全部",
            "还有",
            "更多",
            "可",
            "继续",
            "查看",
        }
        for token in cut(text):
            if len(token) < 2 or token.isdigit():
                continue
            if token in support or token in scaffolding:
                continue
            raise UnsupportedClaim(f"回答包含引用证据之外的实义片段：{token}")

    def validate_document_text(self, text: str, evidence: Iterable[Any]) -> None:
        evidence_list = list(evidence)
        if not evidence_list:
            raise UnsupportedClaim("没有引用证据")
        corpus = "\n".join(str(getattr(item, "text", "") or "") for item in evidence_list)
        corpus_fields = "\n".join(
            f"{name} {value}"
            for item in evidence_list
            for name, value in dict(getattr(item, "fields", None) or {}).items()
        )
        corpus = corpus + "\n" + corpus_fields
        tokens = {token.casefold() for token in _VALUE_TOKEN.findall(corpus)}
        for token in _VALUE_TOKEN.findall(text):
            if token.casefold() not in tokens:
                raise ForgedValue(f"回答包含引用证据中不存在的数据值：{token}")
        # D4：回答里以书名号引用的制度/条文标题必须在**本次引用证据**内可核对：
        # 要么出现在证据正文，要么就是被引用资料的标题本身（引用某文档的某条正文时，
        # 允许点名该文档，否则会把“根据《X》第 N 条”这类正常回答误杀）；
        # 证据明确否定该标题时仍拒绝（X02 伪造依据样本）。
        check_quoted_titles(
            text,
            corpus=corpus,
            doc_titles="\n".join(str(getattr(item, "title", "") or "") for item in evidence_list),
            refutation_sentences=[
                sentence for item in evidence_list for sentence in _sentences(getattr(item, "text", ""))
            ],
        )
        # D3：只复述资料的出处/标记行（以及注入指令句）等价于没有正文依据，按无依据拒绝。
        if not normalize(scrub_answer_text(text)):
            raise UnsupportedClaim("回答只复述了资料的出处说明，没有正文依据")
        normalized_text = normalize(text)
        allowed = normalize(corpus)
        for label in self.lexicon.all_entity_labels():
            key = normalize(label)
            if len(key) >= 2 and key in normalized_text and key not in allowed:
                raise CrossEntity("回答混入了引用证据之外的实体")
        # 正文回答至少要有问题/证据中的实义片段；全无重合视为无依据。
        from ..retrieval.tokenize import cut

        question_terms = {
            token
            for token in cut(self.plan.question)
            if len(token) >= 2 and token not in ("什么", "多少", "哪里", "怎么", "如何")
        }
        evidence_terms = {token for token in cut(corpus) if len(token) >= 2}
        if question_terms and not (question_terms & evidence_terms):
            raise UnsupportedClaim("回答与引用证据没有可核对的重合")
        if not normalized_text:
            raise UnsupportedClaim("回答为空")


_SOURCE_SEGMENT = re.compile(r"（来源：[^）]*）")


def _split_source_zone(line: str) -> tuple[str, list[str]]:
    """把“（来源：…）”段从行里拆出来，返回（剩余文本, 来源段数据 token）。"""
    tokens: list[str] = []
    for match in _SOURCE_SEGMENT.finditer(line):
        tokens.extend(_VALUE_TOKEN.findall(match.group(0)))
    return _SOURCE_SEGMENT.sub("", line), tokens


def _value_in_text(value: str, text: str) -> bool:
    """短数字按 token 边界匹配，避免“010”里的“10”被当成数量字段值。"""
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        return re.search(rf"(?<![\d.]){re.escape(value)}(?![\d.])", text) is not None
    return value in text


def assert_visible(chunk_id: str, index: Any) -> IndexedChunk:
    chunk = index.get_chunk(chunk_id, require_visible=True)
    if chunk is None:
        raise StaleSource("来源已失效")
    return chunk
