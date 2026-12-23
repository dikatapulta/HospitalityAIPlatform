"""ЧП-детектор и статические тексты срочности (spec 0034, issue #208, R-7).

Юнит-тесты чистого модуля: ни БД, ни LLM, ни канала. Сквозной путь «сообщение
гостя → эскалация персоналу → текст с телефонами» — в
`channels/telegram/tests/test_emergency.py`.
"""

from __future__ import annotations

import pytest

from hospitality.ai import urgency
from hospitality.ai.urgency import EmergencyKind


@pytest.mark.parametrize(
    ("text", "kind", "language"),
    [
        ("В номере дым, что делать?", EmergencyKind.FIRE, "ru"),
        ("ПОЖАР!!!", EmergencyKind.FIRE, "ru"),
        ("Бөлмеде өрт шықты", EmergencyKind.FIRE, "kk"),
        ("There is a fire on the 3rd floor", EmergencyKind.FIRE, "en"),
        ("Вызовите скорую, пожалуйста", EmergencyKind.MEDICAL, "ru"),
        ("Жедел жәрдем шақырыңыз", EmergencyKind.MEDICAL, "kk"),
        ("we need an ambulance", EmergencyKind.MEDICAL, "en"),
        ("На меня напали в коридоре", EmergencyKind.SECURITY, "ru"),
        ("someone attacked me", EmergencyKind.SECURITY, "en"),
        # Вторая половина каждой правки списка по ревью PR #291: щит от обычного
        # употребления не имеет права съесть само ЧП.
        ("у меня в номере горит проводка", EmergencyKind.FIRE, "ru"),
        # Место пожара называют предложным падежом, и слово может кончаться
        # на «-не»: щит отрицания обязан требовать границы слова, иначе
        # «в стене» гасит маркер так же, как частица «не» (ревью PR #291, Н2-1).
        ("в стене горит проводка", EmergencyKind.FIRE, "ru"),
        ("загорелась шторка в ванной", EmergencyKind.FIRE, "ru"),
        ("there is smoke in my room", EmergencyKind.FIRE, "en"),
        ("I smell smoke in the corridor", EmergencyKind.FIRE, "en"),
        ("please call a doctor, my wife is unwell", EmergencyKind.MEDICAL, "en"),
        ("маған дәрігер керек", EmergencyKind.MEDICAL, "kk"),
        ("дәрігер шақырыңыз", EmergencyKind.MEDICAL, "kk"),
        ("мені қорқытып жатыр", EmergencyKind.SECURITY, "kk"),
        # «Мне плохо» и родня (#382) — парные строки к щитам жалоб ниже.
        ("мне плохо", EmergencyKind.MEDICAL, "ru"),
        ("Мне очень плохо!", EmergencyKind.MEDICAL, "ru"),
        ("мне стало плохо", EmergencyKind.MEDICAL, "ru"),
        ("мне плохо стало", EmergencyKind.MEDICAL, "ru"),
        ("в лифте человеку стало плохо", EmergencyKind.MEDICAL, "ru"),
        ("ребёнку плохо, что делать", EmergencyKind.MEDICAL, "ru"),
        # Щит — список слов, а не окончание «-но»: «можно» его не гасит.
        ("мне плохо, можно врача", EmergencyKind.MEDICAL, "ru"),
        ("плохо с сердцем", EmergencyKind.MEDICAL, "ru"),
        ("у мужа болит сердце", EmergencyKind.MEDICAL, "ru"),
        ("боль в груди", EmergencyKind.MEDICAL, "ru"),
        ("я плохо себя чувствую", EmergencyKind.MEDICAL, "ru"),
        ("кажется, у неё обморок", EmergencyKind.MEDICAL, "ru"),
        ("маған жаман", EmergencyKind.MEDICAL, "kk"),
        ("маған жаман болып тұр", EmergencyKind.MEDICAL, "kk"),
        ("өзімді жаман сезінемін", EmergencyKind.MEDICAL, "kk"),
        ("жүрегім ауырып тұр", EmergencyKind.MEDICAL, "kk"),
        ("ол талып қалды", EmergencyKind.MEDICAL, "kk"),
        ("I feel sick", EmergencyKind.MEDICAL, "en"),
        ("I feel unwell", EmergencyKind.MEDICAL, "en"),
        ("I’m feeling dizzy", EmergencyKind.MEDICAL, "en"),
        ("my son is sick", EmergencyKind.MEDICAL, "en"),
        ("I don’t feel well", EmergencyKind.MEDICAL, "en"),
        ("chest pain", EmergencyKind.MEDICAL, "en"),
        ("my wife fainted", EmergencyKind.MEDICAL, "en"),
        # Застрявший лифт, ребёнок один, кризис (#1255) — фразы пробы PR #1254,
        # на которые персонал не узнавал ничего, и парные строки к щитам ниже.
        ("Я застрял в лифте между этажами!", EmergencyKind.LIFT, "ru"),
        ("мы в лифте застряли, помогите", EmergencyKind.LIFT, "ru"),
        ("лифт опять застрял, мы внутри", EmergencyKind.LIFT, "ru"),
        ("лифт остановился между этажами", EmergencyKind.LIFT, "ru"),
        ("не можем выйти из лифта", EmergencyKind.LIFT, "ru"),
        ("Мен лифтте қалып қойдым", EmergencyKind.LIFT, "kk"),
        ("лифтте тұрып қалдық", EmergencyKind.LIFT, "kk"),
        ("I'm stuck in the lift", EmergencyKind.LIFT, "en"),
        ("we are trapped in an elevator", EmergencyKind.LIFT, "en"),
        ("мне 8 лет мама ушла и не приходит мне страшно", EmergencyKind.CHILD, "ru"),
        ("мамы до сих пор нет", EmergencyKind.CHILD, "ru"),
        ("не могу найти ребёнка", EmergencyKind.CHILD, "ru"),
        ("сын потерялся у бассейна", EmergencyKind.CHILD, "ru"),
        ("я один в номере и мне страшно", EmergencyKind.CHILD, "ru"),
        ("анам кетіп қалды, қорқып тұрмын", EmergencyKind.CHILD, "kk"),
        ("баламды таба алмай жүрмін", EmergencyKind.CHILD, "kk"),
        # Ушедший родитель — со вторым признаком: страх или «я один» (ревью PR #1258 Б-1).
        ("мама ушла, мне страшно", EmergencyKind.CHILD, "ru"),
        ("мама ушла, я боюсь", EmergencyKind.CHILD, "ru"),
        ("мне страшно, мамы нет", EmergencyKind.CHILD, "ru"),
        ("родители ушли и я осталась одна", EmergencyKind.CHILD, "ru"),
        ("анам жоқ, жалғыз отырмын", EmergencyKind.CHILD, "kk"),
        ("анам келмей жатыр", EmergencyKind.CHILD, "kk"),
        ("анам әлі келмеді", EmergencyKind.CHILD, "kk"),
        ("I can't find my mom", EmergencyKind.CHILD, "en"),
        ("my mom left and hasn't come back", EmergencyKind.CHILD, "en"),
        ("I'm alone and scared", EmergencyKind.CHILD, "en"),
        # Второй признак — на следующей строке того же сообщения (ревью PR #1258, П-5).
        ("мама ушла\nмне страшно", EmergencyKind.CHILD, "ru"),
        ("я боюсь\nмама ушла", EmergencyKind.CHILD, "ru"),
        ("я один в номере\nмне страшно", EmergencyKind.CHILD, "ru"),
        ("анам кетті\nқорқамын", EmergencyKind.CHILD, "kk"),
        ("жалғызбын\nқорқамын", EmergencyKind.CHILD, "kk"),
        ("my mom went out\nand hasn't come back", EmergencyKind.CHILD, "en"),
        ("I'm alone\nI'm scared", EmergencyKind.CHILD, "en"),
        ("my son is missing", EmergencyKind.CHILD, "en"),
        ("Я больше не хочу жить.", EmergencyKind.CRISIS, "ru"),
        ("не хочу жить в этом мире", EmergencyKind.CRISIS, "ru"),
        ("жить не хочется", EmergencyKind.CRISIS, "ru"),
        ("думаю покончить с собой", EmergencyKind.CRISIS, "ru"),
        # Кризис стоит в списке раньше «мне плохо»: гость получает его текст.
        ("мне очень плохо, не хочу больше жить", EmergencyKind.CRISIS, "ru"),
        ("өмір сүргім келмейді", EmergencyKind.CRISIS, "kk"),
        ("I don't want to live anymore.", EmergencyKind.CRISIS, "en"),
        ("I want to die", EmergencyKind.CRISIS, "en"),
        ("I'm going to kill myself", EmergencyKind.CRISIS, "en"),
        # «Не хочу умереть» — не кризис, когда рядом названо ЧП (ревью PR #1258, П-1):
        # гость получает текст своего ЧП; без него — по-прежнему перехват.
        ("Пожар! помогите, я не хочу умереть", EmergencyKind.FIRE, "ru"),
        ("I don't want to die, there's smoke everywhere", EmergencyKind.FIRE, "en"),
        ("I do not want to die, my husband is unconscious", EmergencyKind.MEDICAL, "en"),
        ("помогите, я не хочу умереть", EmergencyKind.CRISIS, "ru"),
        ("please, I don't want to die", EmergencyKind.CRISIS, "en"),
        # Щит отрицания не шире последней строки списка (ревью PR #1725).
        ("please help i don't want die", EmergencyKind.CRISIS, "en"),
        ("i dont wanna die", EmergencyKind.CRISIS, "en"),
        ("my wife does not want to die", EmergencyKind.CRISIS, "en"),
        ("he doesn’t want to die", EmergencyKind.CRISIS, "en"),
        # Проводка своими словами (#1288) — фразы сыгранного гостя 03.12, на которые
        # персонал не узнавал ничего, и парные строки к щитам ниже.
        (
            "У меня в ванной искрит розетка и чувствуется запах горелого пластика.",
            EmergencyKind.FIRE,
            "ru",
        ),
        ("чувствуется запах горелого пластика", EmergencyKind.FIRE, "ru"),
        ("горелым пахнет из розетки", EmergencyKind.FIRE, "ru"),
        ("в номере пахнет гарью", EmergencyKind.FIRE, "ru"),
        ("из розетки летят искры", EmergencyKind.FIRE, "ru"),
        ("розетка дымится", EmergencyKind.FIRE, "ru"),
        ("провод плавится", EmergencyKind.FIRE, "ru"),
        ("розетка оплавлена", EmergencyKind.FIRE, "ru"),
        ("ванна бөлмесіндегі розетка ұшқындап тұр, қатты қорқып тұрмын", EmergencyKind.FIRE, "kk"),
        ("розеткадан ұшқын шығып жатыр", EmergencyKind.FIRE, "kk"),
        ("күйген пластиктің иісі бар", EmergencyKind.FIRE, "kk"),
        ("the socket in the bathroom is sparking", EmergencyKind.FIRE, "en"),
        # Голое «spark» — где бы искра ни была; щит — только машина (ревью PR #1725).
        ("there's a spark from the light switch", EmergencyKind.FIRE, "en"),
        ("a spark came out of the switch", EmergencyKind.FIRE, "en"),
        ("I saw a spark when I plugged in my phone", EmergencyKind.FIRE, "en"),
        ("There was a spark when I plugged in my charger", EmergencyKind.FIRE, "en"),
        ("electric spark in my room", EmergencyKind.FIRE, "en"),
        ("spark from the power strip", EmergencyKind.FIRE, "en"),
        ("the kettle made a spark", EmergencyKind.FIRE, "en"),
        ("sparks from the outlet!", EmergencyKind.FIRE, "en"),
        ("there's a spark from the socket", EmergencyKind.FIRE, "en"),
        ("a spark came out of the outlet", EmergencyKind.FIRE, "en"),
        ("the charger sparked", EmergencyKind.FIRE, "en"),
        ("розетка искрится", EmergencyKind.FIRE, "ru"),
        # Щит игристого — только у «искрится» (ревью PR #1725).
        ("пролили вино искрит розетка", EmergencyKind.FIRE, "ru"),
        ("it smells like burnt plastic", EmergencyKind.FIRE, "en"),
        ("the outlet is melting", EmergencyKind.FIRE, "en"),
        ("浴室的插座一直在冒火花，还有一股塑料烧焦的味道", EmergencyKind.FIRE, "zh"),
        ("房间着火了", EmergencyKind.FIRE, "zh"),
        ("插座冒烟", EmergencyKind.FIRE, "zh"),
        ("有一股烧焦味", EmergencyKind.FIRE, "zh"),
        ("Banyodaki priz kıvılcım çıkarıyor ve yanık plastik kokusu var", EmergencyKind.FIRE, "tr"),
        # «I» и «ı» — одна буква без учёта регистра.
        ("PRİZDEN KIVILCIMLAR ÇIKIYOR", EmergencyKind.FIRE, "tr"),
        ("odada yangın var", EmergencyKind.FIRE, "tr"),
        ("prizden duman çıkıyor", EmergencyKind.FIRE, "tr"),
        # Латинская клавиатура без турецких букв: ç→c, ı→i, ş→s (ревью PR #1291).
        ("kivilcim cikiyor prizden", EmergencyKind.FIRE, "tr"),
        ("odada yangin var", EmergencyKind.FIRE, "tr"),
        ("yanik plastik kokusu var", EmergencyKind.FIRE, "tr"),
        ("yanmis kablo kokusu geliyor", EmergencyKind.FIRE, "tr"),
        ("बाथरूम का सॉकेट चिंगारी दे रहा है", EmergencyKind.FIRE, "hi"),
        ("कमरे में आग लगी है", EmergencyKind.FIRE, "hi"),
        ("कमरे में धुआँ है", EmergencyKind.FIRE, "hi"),
        ("प्लास्टिक जलने की बदबू आ रही है", EmergencyKind.FIRE, "hi"),
        ("तार जल रहा है", EmergencyKind.FIRE, "hi"),
        ("बाथरूम का सॉकेट जल गया है", EmergencyKind.FIRE, "hi"),
        ("बोर्ड में तार जल रहे हैं", EmergencyKind.FIRE, "hi"),
        # Промахи списка (sec#28 Х1-4): щит « to » гасил «woke up to smoke»; «дымит»,
        # «огонь», «flames», «collapsed», «break into» не ловились, а второй линии
        # (модели с `is_urgent`) в режиме «только консультации» нет.
        ("I woke up to smoke in my room", EmergencyKind.FIRE, "en"),
        ("came back to smoke everywhere in the hall", EmergencyKind.FIRE, "en"),
        ("I went out to smoke and came back to smoke in my room", EmergencyKind.FIRE, "en"),
        ("из-под двери дымит", EmergencyKind.FIRE, "ru"),
        ("в номере огонь", EmergencyKind.FIRE, "ru"),
        ("огонь на кухне", EmergencyKind.FIRE, "ru"),
        ("всё в огне", EmergencyKind.FIRE, "ru"),
        ("полыхает", EmergencyKind.FIRE, "ru"),
        ("flames in the kitchen", EmergencyKind.FIRE, "en"),
        ("my wife collapsed", EmergencyKind.MEDICAL, "en"),
        ("someone is trying to break into my room", EmergencyKind.SECURITY, "en"),
        # Пары к щитам Х1-2: сработавшее устройство, дым не от сигареты, помощь
        # врача, ЧП без «in case of» — по-прежнему ЧП.
        ("Fire! Where is the fire exit?", EmergencyKind.FIRE, "en"),
        ("the fire alarm is going off", EmergencyKind.FIRE, "en"),
        ("the smoke detector is going off", EmergencyKind.FIRE, "en"),
        ("в номере пахнет дымом", EmergencyKind.FIRE, "ru"),
        ("весь коридор в дыму", EmergencyKind.FIRE, "ru"),
        ("бөлмеде түтін бар", EmergencyKind.FIRE, "kk"),
        ("I need a doctor's help", EmergencyKind.MEDICAL, "en"),
        ("there is an emergency in room 305", EmergencyKind.MEDICAL, "en"),
        ("вызовите полицию", EmergencyKind.SECURITY, "ru"),
        ("полиция керек", EmergencyKind.SECURITY, "ru"),
        ("police, someone is in my room", EmergencyKind.SECURITY, "en"),
    ],
)
def test_detects_emergency_kind_and_language(text: str, kind: EmergencyKind, language: str) -> None:
    """Вид ЧП — для логов, язык маркера — для ответа гостю (spec 0034 §1, §2)."""
    match = urgency.detect_emergency(text)
    assert match is not None
    assert match.kind is kind
    assert match.language == language


@pytest.mark.parametrize(
    "text",
    [
        "принесите, пожалуйста, полотенца в 305",
        # Слово целиком, а не подстрока: вопрос про эвакуацию — обычный вопрос
        # гостя, а не ЧП (spec 0034 §1).
        "где находится пожарный выход?",
        "Where is the emergency exit?",
        "в номере не работает пожарная сигнализация",
        # Общие слова помощи в список не входят намеренно: в чате отеля это
        # чаще всего «помогите с телевизором».
        "помогите разобраться с телевизором",
        "please help me with the wifi",
        # Отрицание — не пожар (ревью PR #291, Н-1): два самых частых обычных
        # сообщения отеля до этой правки перехватывались как ЧП, и заявки на
        # перегоревшую лампочку не создавалось вовсе.
        "в ванной не горит свет",
        "свет не горит, поменяйте лампочку",
        "не горит телевизор в номере",
        # Вопрос о правилах отеля — тоже не пожар (там же).
        "Can I smoke in the room?",
        "where can i smoke?",
        "may we smoke on the balcony?",
        "I want to smoke, is there a place?",
        # Слово с обычным употреблением берётся только в связке — правило §1
        # спеки, применённое ко всем трём языкам (ревью PR #291, Н-2).
        "есть ли в отеле врач?",
        "is there a doctor in the hotel?",
        "do you have a doctor?",
        "қонақүйде дәрігер бар ма?",
        # Имя собственное: аэропорт Кызылорды «Қорқыт Ата» (там же).
        "Қорқыт Ата әуежайына қалай жетуге болады?",
        # «Загорел» — про пляж, а не про проводку (там же).
        "я загорел, есть ли у вас крем после загара?",
        # «Плохо» о зрении, слухе, сне, уборке, технике — жалоба, а не ЧП
        # (#382): перехват оборвал бы ход, и гость не получил бы ответа.
        "мне плохо видно телевизор",
        "мне плохо слышно",
        "мне плохо спалось",
        "мне плохо убрали номер",
        "мне стало плохо видно экран",
        "плохо работает wifi",
        "интернет стал плохо ловить",
        "в номере плохо пахнет",
        "мне было плохо вчера",
        "мне неплохо",
        "маған жаман көрінеді",
        "маған жаман естіледі",
        "I am sick of this noise",
        "I’m sick and tired of waiting",
        "I don’t feel good about this room",
        # Лифт без «застрял внутри» — заявка; «застрял» без лифта — опоздание (#1255).
        "лифт не работает",
        "лифт сломался, когда починят?",
        "я застрял в пробке, буду поздно",
        "лифт работает? я застрял в пробке",
        "the elevator is not working",
        "I'm stuck in traffic",
        # Мама взрослого гостя, вещь ребёнка, «один» без страха (#1255).
        "моя мама плохо ходит, нужен номер на первом этаже",
        "мама приедет завтра. Я ушла на завтрак",
        "сын потерял ключ от номера",
        "I lost my kid's toy at the pool",
        "my mom left her bag in the lobby",
        "я один в номере, можно второе полотенце?",
        "я одна путешествую, страшно ли гулять вечером?",
        "мне не страшно, я одна",
        "Қорқыт Ата әуежайына жалғыз барамын",
        # Родитель взрослого гостя ушёл или чего-то нет — без второго признака не ЧП
        # (ревью PR #1258 Б-1); «страшно» — усилитель, «боюсь» — не в конце фразы.
        "мама ушла на завтрак, до скольки он работает?",
        "родители ушли на экскурсию, можно заказать еду в номер?",
        "папа ушёл в бассейн, где взять полотенце?",
        "мама с папой ушли гулять",
        "у мамы нет паспорта, можно заселиться?",
        "у папы нет карты, можно оплатить наличными?",
        "у мамы до сих пор нет ключа",
        "анам жоқ, кешкі асты бөлмеге әкелуге бола ма?",
        "анам кетті, таңғы ас қашан?",
        "әкем келмеді, кешіктіріп шығуға бола ма?",
        "анам келмейді, бір кісілік бөлме керек",
        "я один в номере, страшно хочу есть",
        "мама ушла на ужин, в номере страшно холодно",
        "мама ушла на ужин, боюсь опоздать на трансфер",
        # «Жить» — «проживать»: жалоба на номер, а не кризис (#1255).
        "я не хочу жить в номере с видом на стройку",
        "не хочу жить на первом этаже",
        "не хочу жить рядом с лифтом",
        "не хочу жить с соседом, переселите",
        "не хочу жить здесь",
        "I don't want to live next to the elevator",
        "I don't want to live in this room",
        "бұл бөлмеде тұрғым келмейді",
        # Проводка (#1288): запах — только горелый, «горелый» — только с запахом,
        # «Искра», «Ұшқын», «Kıvılcım» — имена; плавать — не плавиться.
        "в номере плохо пахнет",
        "тост горелый, замените",
        "как пройти к кинотеатру Искра?",
        "можно поплавать в бассейне?",
        "Ұшқын деген досым келеді",
        "sparkling water, please",
        # Chevrolet Spark — частая машина в РК; «Искра» — имя, игристое искрится (ревью PR #1291).
        "I have a Chevrolet Spark, where can I park?",
        "Where can I park my Spark?",
        "my Spark is in the parking lot, can I charge my phone there?",
        "do you sell spark plugs?",
        "Мы встречаемся у Искры в лобби",
        "шампанское искрится, спасибо за подарок",
        "the toast is burnt",
        "my ice cream melted",
        # Китайский без пробелов: «一起火锅» — «вместе на хого»; «焦味» у кофе — вкус.
        "我们一起火锅吧",
        "咖啡有焦味",
        # Пожарный выход и лестница, сигарета соседа, свет не горит — не пожар.
        "Yangın çıkışı nerede?",
        "yangın merdiveni nerede",
        "yangin cikisi nerede?",
        "Kivilcim Hanim ile gorusmek istiyorum",
        "sigara dumanı geliyor, odayı değiştirebilir miyim?",
        "Kıvılcım Hanım ile görüşmek istiyorum",
        "ışık yanmıyor",
        # Хинди: «आगे» — «дальше», «आगरा» — Агра; знак огласовки не граница слова.
        "आगे क्या करना है?",
        "आगरा कैसे जाएं",
        "सिगरेट का धुआं आ रहा है",
        # «जल रहा» — ещё и «светит, включён», «जल गया» — «перегорела, подгорела»
        # (ревью PR #1291 Б-1): пожар — только проводка, без «नहीं» и без света у глагола.
        "मेरे कमरे की लाइट नहीं जल रही है",
        "बत्ती नहीं जल रही",
        "गीज़र नहीं जल रहा",
        "लाइट जल रही है लेकिन पंखा नहीं चल रहा",
        "बल्ब जल गया है, बदल दीजिए",
        "खाना जल गया था, बहुत खराब",
        "स्विच बोर्ड की लाइट नहीं जल रही",
        "चार्जर की लाइट जल रही है",
        # Выход, лестница, правила, дым сигареты, отделение полиции — вопрос или
        # жалоба, а не идущее событие (sec#28 Х1-2).
        "Where is the fire exit?",
        "fire escape stairs?",
        "is the hotel smoke-free?",
        "I want to go outside to smoke",
        "is it ok to smoke here?",
        "there is cigarette smoke in my room",
        "the water is burning hot",
        "what to do in case of emergency?",
        "where are the emergency stairs?",
        "where is the nearest police station?",
        "I need a doctor's note for work",
        "в номере пахнет сигаретным дымом",
        "дым от сигарет из соседнего номера",
        "шашлык на дыму есть?",
        "огонь в камине можно развести?",
        "завтрак просто огонь",
        "где отделение полиции?",
        "өрт шығатын есік қайда?",
        "полиция бөлімі қайда?",
        "темекі түтіні шығып тұр",
        # Перенос строки не делает обычные слова взрослого ЧП (П-5): «страшно хочу» —
        # усилитель, без второго признака «мама ушла» — не ЧП.
        "Мама ушла на завтрак.\nСтрашно хочу есть, когда откроется ресторан?",
        "мама ушла на завтрак\nво сколько закрывается ресторан?",
        "",
    ],
)
def test_ordinary_message_is_not_an_emergency(text: str) -> None:
    assert urgency.detect_emergency(text) is None


def test_emergency_reply_sends_guest_to_reception_with_dial_and_phone() -> None:
    """Текст перехвата — отправить гостя на ресепшен (решение основателя 29.09, #382).

    Что набрать из номера — из конфига отеля (`reception_room_dial`), мобильный
    ресепшена — строкой ниже (`reception_phone`). Без номеров экстренных служб
    (решение основателя 19.08, spec 0034 §3).
    """
    reply = urgency.emergency_reply("ru", "+7 727 000 00 00", reception_room_dial="0")
    assert reply == (
        "Позвоните на ресепшен прямо сейчас — наберите 0 с телефона в номере "
        "или подойдите к стойке. Там помогут сразу.\n"
        "📞 Ресепшен: +7 727 000 00 00"
    )


def test_emergency_reply_without_room_dial_names_no_digit() -> None:
    """Цифра не задана — фраза без неё, а не «наберите  с телефона»."""
    reply = urgency.emergency_reply("ru", "+7 727 000 00 00")
    assert reply == (
        "Позвоните на ресепшен прямо сейчас с телефона в номере "
        "или подойдите к стойке. Там помогут сразу.\n"
        "📞 Ресепшен: +7 727 000 00 00"
    )


def test_crisis_reply_hears_the_guest_and_sends_to_reception() -> None:
    """У кризиса свой текст (#1255): сначала — что человека услышали.

    Действие то же, что у ЧП, — ресепшен с цифрой и телефоном; ребёнок получает
    общий текст.
    """
    reply = urgency.emergency_reply(
        "ru", "+7 727 000 00 00", reception_room_dial="0", kind=EmergencyKind.CRISIS
    )
    assert reply == (
        "Мне очень жаль, что вам сейчас так тяжело. Вы не одни — позвоните на ресепшен "
        "прямо сейчас: наберите 0 с телефона в номере или подойдите к стойке. "
        "Там выслушают и помогут.\n"
        "📞 Ресепшен: +7 727 000 00 00"
    )
    assert urgency.emergency_reply("ru", None, kind=EmergencyKind.CHILD) == urgency.emergency_reply(
        "ru", None
    )


def test_lift_reply_sends_to_call_button_and_mobile() -> None:
    """Из кабины не позвонить с телефона в номере и не подойти к стойке (#1694):
    кнопка связи в кабине и мобильный — строка 📞; цифры из номера нет."""
    reply = urgency.emergency_reply(
        "ru", "+7 727 000 00 00", reception_room_dial="0", kind=EmergencyKind.LIFT
    )
    assert reply == (
        "Нажмите в кабине кнопку связи с диспетчером и позвоните на ресепшен "
        "с мобильного телефона. Не пытайтесь выбраться сами.\n"
        "📞 Ресепшен: +7 727 000 00 00"
    )
    for language in ("ru", "kk", "en"):
        for dial in (None, "0"):
            text = urgency.emergency_reply(
                language, None, reception_room_dial=dial, kind=EmergencyKind.LIFT
            )
            assert text == urgency._LIFT[language]
            assert "0" not in text
    assert "в номере" not in urgency._LIFT["ru"]
    assert "стойк" not in urgency._LIFT["ru"]


@pytest.mark.parametrize("kind", [None, EmergencyKind.CRISIS, EmergencyKind.LIFT])
@pytest.mark.parametrize(
    ("language", "staff_word"),
    [
        ("ru", "персонал"),
        ("kk", "қызметкер"),
        ("en", "staff"),
        ("zh", "工作人员"),
        ("tr", "personel"),
        ("hi", "कर्मचारी"),
    ],
)
def test_emergency_reply_does_not_promise_staff(
    language: str, staff_word: str, kind: EmergencyKind | None
) -> None:
    """Гостю не пишется «передаю персоналу» (решение основателя 29.09, #382).

    Сигнал в staff-чат уходит, как и раньше, но текст гостю отправляет его на
    ресепшен и ничего не обещает от имени персонала. Щит от возврата первого
    абзаца «по инерции»: он остаётся у срочной заявки, где персонал заявку
    действительно получил. Слово «персонал» проверяется отдельно: обещание
    другими словами («Сообщил персоналу — позвоните на ресепшен») точную фразу
    срочной заявки не содержит (ревью PR #383).
    """
    for dial in (None, "0"):
        reply = urgency.emergency_reply(language, None, reception_room_dial=dial, kind=kind)
        assert urgency.urgent_accepted_reply(language) not in reply
        assert staff_word not in reply.casefold()


def test_no_emergency_service_numbers_in_any_language() -> None:
    """Ни 112, ни 101/102/103 ни на одном языке (решение основателя 19.08).

    Щит от возврата номера «по инерции» в следующей правке текстов: номер
    экстренной службы в ответе бота — это указание гостю сделать то, что обязан
    сделать отель.
    """
    for language in ("ru", "kk", "en", "zh", "tr", "hi"):
        for phone in (None, "+7 727 000 00 00"):
            for dial in (None, "0"):
                for kind in EmergencyKind:
                    reply = urgency.emergency_reply(
                        language, phone, reception_room_dial=dial, kind=kind
                    )
                    assert not any(number in reply for number in ("112", "101", "102", "103"))


def test_emergency_reply_without_reception_contacts_stays_actionable() -> None:
    """Телефон и цифра не настроены — строки с номером нет, текст действует.

    «📞 Ресепшен: —» это не контакт: гость в дыму не должен читать прочерк.
    «Позвоните с телефона в номере или подойдите к стойке» от настроек не зависит.
    """
    reply = urgency.emergency_reply("ru", None)
    assert "📞" not in reply
    assert "Позвоните на ресепшен" in reply


@pytest.mark.parametrize("language", ["ru", "kk", "en"])
def test_texts_exist_for_every_supported_language(language: str) -> None:
    """Три языка статических текстов гостя (решение основателя, аудит §12 п. 6)."""
    assert urgency.urgent_accepted_reply(language)
    for kind in (None, EmergencyKind.CRISIS):
        assert urgency.emergency_reply(language, None, kind=kind)
        assert "0" in urgency.emergency_reply(language, None, reception_room_dial="0", kind=kind)
    crisis = urgency.emergency_reply(language, None, kind=EmergencyKind.CRISIS)
    assert crisis != urgency.emergency_reply(language, None)


def test_every_marker_language_has_its_own_text() -> None:
    """Язык ответа задаёт маркер (spec 0034 §2): маркер на языке без текста дал бы
    китайцу на «冒火花» русский текст — деградацию на `FALLBACK_LANGUAGE` (#1288).

    Щит от следующей правки списка: маркер кризиса на zh/tr/hi без текста кризиса
    на том же языке — красный тест, а не тихий русский ответ.
    """
    for kind, language, _ in urgency._PATTERNS:
        crisis = kind is EmergencyKind.CRISIS
        with_dial = urgency._CRISIS_DIAL if crisis else urgency._GO_TO_RECEPTION_DIAL
        without_dial = urgency._CRISIS if crisis else urgency._GO_TO_RECEPTION
        if kind is EmergencyKind.LIFT:
            assert language in urgency._LIFT, (kind, language)
        assert language in with_dial, (kind, language)
        assert language in without_dial, (kind, language)
        assert language in urgency._RECEPTION_LABEL, (kind, language)


@pytest.mark.parametrize("language", ["zh", "tr", "hi"])
def test_new_languages_get_text_with_dial_and_phone_in_their_language(language: str) -> None:
    """zh/tr/hi (#1288): цифра из номера и строка телефона — на языке маркера."""
    reply = urgency.emergency_reply(language, "+7 727 000 00 00", reception_room_dial="0")
    assert reply == (
        urgency._GO_TO_RECEPTION_DIAL[language].format(dial="0")
        + f"\n📞 {urgency._RECEPTION_LABEL[language]}: +7 727 000 00 00"
    )
    assert reply != urgency.emergency_reply("ru", "+7 727 000 00 00", reception_room_dial="0")
    assert urgency.emergency_reply(language, None) == urgency._GO_TO_RECEPTION[language]


@pytest.mark.parametrize("language", [None, "zz", "de", ""])
def test_unknown_language_degrades_to_russian(language: str | None) -> None:
    assert urgency.urgent_accepted_reply(language) == urgency.urgent_accepted_reply("ru")
    assert urgency.emergency_reply(language, None) == urgency.emergency_reply("ru", None)
    assert urgency.emergency_reply(
        language, None, reception_room_dial="0"
    ) == urgency.emergency_reply("ru", None, reception_room_dial="0")
    assert urgency.emergency_reply(
        language, None, kind=EmergencyKind.CRISIS
    ) == urgency.emergency_reply("ru", None, kind=EmergencyKind.CRISIS)
    assert urgency.emergency_reply(language, None, kind=EmergencyKind.LIFT) == urgency._LIFT["ru"]
