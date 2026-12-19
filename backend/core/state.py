"""
Определение структуры State для Совета Стратегов в LangGraph.
"""

from typing import TypedDict, Optional, List, Dict, Any


class AgentCouncilState(TypedDict):
    """Общее состояние графа: узел возвращает только те поля, которые изменил."""

    # Идентификатор текущей сессии (для персистентности артефактов)
    thread_id: str

    # Исходная постановка задачи от пользователя
    task: str
    
    # История диалога на этапе уточнения деталей:
    # [{"role": "director", "content": "..."}, {"role": "user", "content": "..."}]
    clarification_dialogue: List[Dict[str, str]]
    
    # Флаг готовности: достаточно ли данных у Директора, чтобы запустить Совет
    is_clarified: bool
    
    # 1. Черновик / Архитектурный концепт от Директора (или обновленный драфт)
    director_draft: str
    
    # 2. Отчет Зама Директора (Devil's Advocate): критика логики, поиск "слона в комнате"
    critic_report: str
    
    # 3. Отчет Реалиста: проверяемые факты, цены, законы и ссылки из Google Search
    realist_report: str

    # Найденные ссылки Google Search Grounding: [{"title": "...", "url": "...", "domain": "..."}]
    sources: List[Dict[str, str]]
    
    # 4. Отчет Зама Реалиста (Скептика данных): стресс-тест данных, проверка на маркетинговый буллшит
    validation_report: str
    
    # 5. Итоговая утвержденная Мастер-Спецификация (собирает Директор на основе всей критики)
    final_specification: str
    
    # Текущий статус графа:
    # "clarifying" | "debating" | "review" | "completed" | "refining" | "aborted"
    status: str
    
    # Обратная связь пользователя, если спецификация отправлена на доработку
    user_feedback: Optional[str]

    # Накопленные метрики расхода токенов и расчетная стоимость ($)
    token_usage: Dict[str, Any]

    # Количество совершенных архитектурных пивотов (0 или 1)
    pivot_count: int

    # Причина отклонения концепта при FATAL_REJECT (None, если вердикт не FATAL_REJECT)
    rejection_reason: Optional[str]

    # Флаг экстренной остановки графа (Double Death)
    is_aborted: bool

    # Прикрепленная Архитектурная ДНК (выжимка из предыдущей успешной сессии)
    reference_dna: Optional[str]

    # Номер текущего прогона (1, 2, 3...)
    current_run: Optional[int]

    # Пресет моделей ("economy" | "standard" | "deep")
    model_preset: str

    # Профиль задачи (домен, флаги needs_gtm, numeric_financial и т.д.)
    task_profile: Dict[str, Any]

    # Реестр верифицированных фактов [U#], [S#], [A#]
    facts_ledger: List[Dict[str, Any]]

    # Реестр опровергнутых гипотез
    failed_hypotheses: List[str]

    # Подтвержденные инварианты архитектуры
    confirmed_invariants: List[str]

    # Результаты выполненных Python-расчетов валидатора
    calculations: List[Dict[str, Any]]

    # Статус валидации данных
    validation_status: str

    # Блокирующие проблемы, выявленные валидатором/критиком
    blocking_issues: List[str]

    # Обнаруженный конфликт ограничений (для constraint_conflict interrupt)
    constraint_conflict: Optional[Dict[str, Any]]

    # Отчет независимого аудита перед ревью
    audit_report: Optional[str]
