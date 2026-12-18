"""Config'in okunması (§14): tek YAML, gizli bilgiler ortamda, prompt ayrı dosyada.

Göreli yollar config dosyasının yanına göredir: çalışma dizinine göre olsaydı, servisi başka
yerden başlatmak boş bir veritabanı ya da başka bir prompt açardı.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError

from mayen.core.context import LANGUAGE_SLOT
from mayen.core.dnd import parse_day, parse_span
from mayen.core.models import ModelConfigError, ModelRegistry
from mayen.core.policy import SystemRoleConfigError, system_table
from mayen.core.reflexes import ReflexConfigError, validate_reflex
from mayen.core.sandbox import is_forbidden_path
from mayen.core.turns import TurnConfigError, Turns
from mayen.ports.dnd import ClockSpan, ScheduleRule
from mayen.ports.events import EventKind
from mayen.ports.models import ModelRecord
from mayen.ports.reflexes import DedupMode, Reflex, ReflexAction, ReflexKind, ReflexStatus
from mayen.ports.sandbox import SandboxLimits
from mayen.ports.tools import Effect, Sensitivity
from mayen.ports.triggers import Fate, Priority, TriggerSource

ACTIVE_MODEL_ENV = "MAYEN_MODEL"

_records = TypeAdapter(dict[str, ModelRecord])


class ConfigError(Exception):
    """Kalıcı yapılandırma hatası: yeniden başlatmak düzeltmez (§14)."""


class _Strict(BaseModel):
    # Yanlış yazılmış bir anahtar sessizce yok sayılırsa varsayılanla çalışılır.
    model_config = ConfigDict(extra="forbid", frozen=True)


class StorageConfig(_Strict):
    path: Path


class PromptConfig(_Strict):
    system: Path
    language: Path  # bağlam bloğunun sonundaki dil kuralı, `{language}` yer tutucusuyla (§8.6)


class TriggerConfig(_Strict):
    voice_priority: Priority
    text_priority: Priority
    max_running: int = Field(ge=1)
    settle_s: float = Field(gt=0)
    response_timeout_s: float = Field(gt=0)
    fates: dict[TriggerSource, Fate]


class ConfirmationConfig(_Strict):
    timeout_s: float = Field(gt=0)


class LoopConfig(_Strict):
    """Ajan döngüsünün dış sınırı (§8.8, §9.1)."""

    max_steps: int = Field(ge=1)  # geçerli çağrı taşıyan cevap sayısı
    max_corrections: int = Field(ge=0)  # bütün çağrıları bozuk cevap sayısı; adım harcamaz


class ChannelConfig(_Strict):
    hosts: list[str] = Field(min_length=1)  # her biri ayrı dinlenir (yerel, tailnet)
    port: int = Field(ge=1, le=65535)


class PanelConfig(_Strict):
    """Panel (§14). Tarayıcıda açık her sayfa sahibin cihazından bağlanabilir; bu yüzden
    yalnızca burada adı geçen adreslerden açılan panel bağlanır."""

    origins: list[str] = []  # tarayıcının Origin başlığıyla birebir karşılaştırılır
    dist: Path | None = None  # derlenmiş panel; verilirse çekirdek onu `/panel/` altında sunar


class WakeConfig(_Strict):
    """Wake word (§6); model STT servisinde, sözü de odur."""

    threshold: float = Field(gt=0, lt=1)  # modelin puanı bunu geçince uyanır
    follow_up_s: float = Field(ge=0)  # asistan sustuktan sonra wake word'süz söz başlama süresi


class SttConfig(_Strict):
    """STT model servisi (§3); model ve boyutu servisin kendi config'inde."""

    url: str
    language: str | None = None  # dinleme dili; verilmezse model kendisi bulur
    # Yoksa her söz tur açar; varsa yalnızca wake word, süren tur ve takip penceresi (§5.1).
    wake: WakeConfig | None = None
    # Varsa yazıya dökülen her sözün sesi (WAV) ve metni buraya yazılır; config'e göre yol.
    # Sahibin açık isteğiyle, izi yeniden çıkarmak için (§10.4: hangi sözün kimin olduğunu sahip
    # seçer). Silinmez, saklama süresi yok (§16.15 açık).
    record_dir: Path | None = None


class WeatherConfig(_Strict):
    """Hava durumu sağlayıcısı (§9.5); anahtarın kendisi değil, ortam değişkeninin adı (§14)."""

    url: str
    api_key_env: str


@dataclass(frozen=True)
class Weather:
    url: str
    key: SecretStr


class ShellyConfig(_Strict):
    """Shelly prizleri (§9.5): ad → cihazın ev ağındaki adresi; parolanın kendisi değil,
    ortam değişkeninin adı (§14). Ad katalogda seçenek olur (§9.1)."""

    password_env: str
    switches: dict[str, str]


@dataclass(frozen=True)
class Shelly:
    hosts: dict[str, str]
    password: SecretStr


class SpeakerConfig(_Strict):
    """Konuşmacı tanıma (§6): izi çıkaran model servisi ve izi kişiye çeviren eşik.

    Eşiğin varsayılanı yoktur: yanlış kabulün (başkası sahip sayılır) ve yanlış reddin (sahip
    tanınmaz, onay yeniden sorulur) bedeli eşit değildir; seçim config'i yazanındır.
    """

    url: str
    threshold: float = Field(gt=0, lt=1)  # kosinüs puanı; en yüksek puan bunu geçerse tanınır


class TtsConfig(_Strict):
    """TTS model servisi (§3). Her çıkış dilinin sesi (§16.3): anahtar, profildeki dil."""

    url: str
    voices: dict[str, str]


class DndScheduleConfig(_Strict):
    days: list[str] = Field(min_length=1)
    start: str
    end: str
    label: str = ""


class DndConfig(_Strict):
    """Rahatsız etme politikası (§12): sessiz saatler ve haftalık program."""

    quiet_hours: str | None = None
    schedules: list[DndScheduleConfig] = []


class MemoryConfig(_Strict):
    """Kalıcı hafıza ve arka plan çıkarımı (§11.2, §11.3)."""

    enabled: bool = True
    idle_seconds: float = Field(default=60.0, ge=0)
    batch_size: int = Field(default=40, ge=1, le=200)
    max_in_context: int = Field(default=20, ge=0, le=100)


class ReflexActionConfig(_Strict):
    tool: str
    arguments: dict[str, Any] = {}


class ReflexConfig(_Strict):
    """YAML'da tanımlı sabit refleks kuralı (§12)."""

    name: str
    kind: ReflexKind
    event_kind: EventKind
    match: dict[str, Any] = {}
    time_span: str | None = None
    dedup: DedupMode = DedupMode.COOLDOWN
    cooldown_s: float = Field(default=60.0, ge=0)
    respect_dnd: bool | None = None
    priority: Priority = Priority.LOW
    action: ReflexActionConfig | None = None
    prompt: str = ""
    sensitivity: Sensitivity = Sensitivity.PERSONAL


class BashConfig(_Strict):
    """İzole kabuk (`bash`, §9.4): ağsız, rootsuz, copy-on-write konteyner."""

    image: str = Field(min_length=1)
    outputs_dir: Path
    allow_read: list[Path] = []
    timeout_s: float = Field(default=30.0, gt=0)
    memory_mb: int = Field(default=512, ge=64)
    cpus: float = Field(default=2.0, gt=0)
    pids_limit: int = Field(default=64, ge=8)
    max_output_chars: int = Field(default=8_000, ge=256)
    max_copy_mb: int = Field(default=100, ge=1)


@dataclass(frozen=True)
class Bash:
    image: str
    outputs_dir: Path
    allow_read: tuple[Path, ...]
    limits: SandboxLimits


@dataclass(frozen=True)
class DndSettings:
    quiet_hours: ClockSpan | None = None
    schedules: tuple[ScheduleRule, ...] = ()


class _File(_Strict):
    storage: StorageConfig
    prompts: PromptConfig
    default_language: str  # tanınmayan kişiye konuşulan dil; tanınanınki profilinde (§8.6)
    triggers: TriggerConfig
    confirmation: ConfirmationConfig
    loop: LoopConfig
    channel: ChannelConfig
    panel: PanelConfig = PanelConfig()
    # Ses birimleri; yalnızca yazılı kanalla çalışan kurulumda yoktur (§7, kısmi çalışma).
    stt: SttConfig | None = None
    tts: TtsConfig | None = None
    # Yoksa söz cihazın kişisinindir (kişisel değilse tanımsız); varsa sesten tanınır (§6).
    speaker: SpeakerConfig | None = None
    # Kimse konuşmadan açılan turun yetkisi, turu açan kaynağa göre (§10.2).
    system_role: dict[TriggerSource, dict[Effect, list[Sensitivity]]]
    # Skill varsayılanlarının üzerine yazılanlar (§9.1); doğrulaması skill'ler bulununca.
    skills: dict[str, dict[str, Any]] = {}
    # Açılabilecek uygulamalar (§9.4): ad → `.desktop` kimliği; ad katalogda seçenek olur.
    apps: dict[str, str] = {}
    weather: WeatherConfig | None = None
    shelly: ShellyConfig | None = None
    dnd: DndConfig = DndConfig()
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    reflexes: list[ReflexConfig] = []
    bash: BashConfig | None = None
    models: dict[str, ModelRecord]


@dataclass(frozen=True)
class Config:
    models: ModelRegistry
    storage_path: Path
    system_prompt: str
    language_rule: str
    default_language: str
    triggers: TriggerConfig
    confirmation: ConfirmationConfig
    loop: LoopConfig
    channel: ChannelConfig
    panel: PanelConfig
    stt: SttConfig | None
    tts: TtsConfig | None
    speaker: SpeakerConfig | None
    system_role: dict[TriggerSource, dict[Effect, list[Sensitivity]]]
    skills: dict[str, dict[str, Any]]
    apps: dict[str, str]
    weather: Weather | None
    shelly: Shelly | None = None
    dnd: DndSettings = DndSettings()
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    reflexes: tuple[Reflex, ...] = ()
    bash: Bash | None = None

    def turns(self) -> Turns:
        return Turns(self.triggers.fates, self.triggers.max_running)


def _read(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return raw


def _relative(config: Path, path: Path) -> Path:
    return config.parent / path.expanduser()


def _language_rule(path: Path) -> str:
    rule = path.read_text(encoding="utf-8")
    if LANGUAGE_SLOT not in rule:
        # Yer tutucusuz kural her kişiye aynı dili söyler; profildeki tercih sessizce düşer.
        raise ConfigError(f"{path}: the language rule has no {LANGUAGE_SLOT}")
    return rule


def _panel(config: Path, panel: PanelConfig) -> PanelConfig:
    if panel.dist is None:
        return panel
    return panel.model_copy(update={"dist": _relative(config, panel.dist)})


def _stt(config: Path, stt: SttConfig | None) -> SttConfig | None:
    if stt is None or stt.record_dir is None:
        return stt
    return stt.model_copy(update={"record_dir": _relative(config, stt.record_dir)})


def _tts(tts: TtsConfig | None, default_language: str) -> TtsConfig | None:
    if tts is not None and default_language not in tts.voices:
        # Tanınmayan kişiye konuşulan dilin sesi yoksa ilk yabancıya asistan susar.
        raise ConfigError(f"tts.voices has no voice for default_language {default_language!r}")
    return tts


def _weather(weather: WeatherConfig | None, env: Mapping[str, str]) -> Weather | None:
    if weather is None:
        return None
    if not env.get(weather.api_key_env):
        # Anahtarsız bir kaynak, sahibin açtığını sandığı ama çalışmayan bir tool olurdu.
        raise ConfigError(f"weather: {weather.api_key_env} is not set (environment or .env)")
    return Weather(weather.url, SecretStr(env[weather.api_key_env]))


def _shelly(shelly: ShellyConfig | None, env: Mapping[str, str]) -> Shelly | None:
    if shelly is None:
        return None
    if not shelly.switches:
        raise ConfigError("shelly.switches is empty")
    for name, host in shelly.switches.items():
        if not name.strip() or not host or any(c in host for c in "/?#@ "):
            # Adres URL'nin içine yazılır; yol ya da kimlik parçası başka bir yere giderdi.
            raise ConfigError(f"shelly.switches.{name}: {host!r} is not a host")
    if not env.get(shelly.password_env):
        raise ConfigError(f"shelly: {shelly.password_env} is not set (environment or .env)")
    return Shelly(dict(shelly.switches), SecretStr(env[shelly.password_env]))


def _apps(apps: dict[str, str]) -> dict[str, str]:
    for name, entry in apps.items():
        if not entry or entry.startswith("-"):
            # Kimlik başlatıcının argv'sinde durur; tireyle başlayan değer bir seçenek olurdu.
            raise ConfigError(f"apps.{name}: {entry!r} is not a desktop entry id")
    return apps


def _dnd(dnd: DndConfig) -> DndSettings:
    try:
        quiet = None if dnd.quiet_hours is None else parse_span(dnd.quiet_hours)
        rules = tuple(
            ScheduleRule(
                tuple(parse_day(d) for d in item.days),
                parse_span(f"{item.start}-{item.end}"),
                item.label,
            )
            for item in dnd.schedules
        )
    except ValueError as e:
        raise ConfigError(f"dnd: {e}") from e
    return DndSettings(quiet, rules)


def with_dotenv(config: Path, env: Mapping[str, str]) -> dict[str, str]:
    """Config'in yanındaki `.env`, ortamın altında: ortamdaki değişken önceliklidir (§14).

    Satırlar `AD=değer`; boş satır ve `#` ile başlayan satır atlanır, değerin çevresindeki
    tırnaklar atılır. Dosya yoksa yalnızca ortam.
    """
    path = config.parent / ".env"
    values: dict[str, str] = {}
    if path.exists():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, value = line.removeprefix("export ").partition("=")
            if not sep or not name.strip():
                # Değerin kendisi hata metnine girmez: bir anahtar olabilir.
                raise ConfigError(f"{path}:{number}: expected NAME=value")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[name.strip()] = value
    return {**values, **env}


def _reflexes(items: list[ReflexConfig]) -> tuple[Reflex, ...]:
    built: list[Reflex] = []
    for idx, item in enumerate(items, 1):
        respect_dnd = (
            (item.kind is ReflexKind.REASONED) if item.respect_dnd is None else item.respect_dnd
        )
        action = (
            None
            if item.action is None
            else ReflexAction(item.action.tool, dict(item.action.arguments))
        )
        reflex = Reflex(
            id=f"cfg:{idx}:{item.name}",
            name=item.name,
            kind=item.kind,
            status=ReflexStatus.ACTIVE,
            event_kind=item.event_kind,
            match=dict(item.match),
            time_span=item.time_span,
            dedup=item.dedup,
            cooldown_s=item.cooldown_s,
            respect_dnd=respect_dnd,
            priority=item.priority,
            action=action,
            prompt=item.prompt,
            sensitivity=item.sensitivity,
            from_config=True,
        )
        validate_reflex(reflex)
        built.append(reflex)
    return tuple(built)


def _bash(config: Path, raw: BashConfig | None) -> Bash | None:
    if raw is None:
        return None
    outputs_dir = _relative(config, raw.outputs_dir)
    roots: list[Path] = []
    for p in raw.allow_read:
        resolved = _relative(config, p)
        if is_forbidden_path(p) or is_forbidden_path(resolved):
            raise ConfigError(f"bash.allow_read: forbidden secret path {p}")
        roots.append(resolved)
    return Bash(
        image=raw.image,
        outputs_dir=outputs_dir,
        allow_read=tuple(roots),
        limits=SandboxLimits(
            timeout_s=raw.timeout_s,
            memory_mb=raw.memory_mb,
            cpus=raw.cpus,
            pids_limit=raw.pids_limit,
            max_output_chars=raw.max_output_chars,
            max_copy_mb=raw.max_copy_mb,
        ),
    )


def load(path: Path, env: Mapping[str, str]) -> Config:
    """Bütün config; her hata `ConfigError` olarak, açılışta yükselir."""
    try:
        file = _File.model_validate(_read(path))
        if ACTIVE_MODEL_ENV not in env:
            raise ModelConfigError(f"{ACTIVE_MODEL_ENV} is not set")
        config = Config(
            models=ModelRegistry(file.models, env[ACTIVE_MODEL_ENV], env),
            storage_path=_relative(path, file.storage.path),
            system_prompt=_relative(path, file.prompts.system).read_text(encoding="utf-8"),
            language_rule=_language_rule(_relative(path, file.prompts.language)),
            default_language=file.default_language,
            triggers=file.triggers,
            confirmation=file.confirmation,
            loop=file.loop,
            channel=file.channel,
            panel=_panel(path, file.panel),
            stt=_stt(path, file.stt),
            tts=_tts(file.tts, file.default_language),
            speaker=file.speaker,
            system_role=file.system_role,
            skills=file.skills,
            apps=_apps(file.apps),
            weather=_weather(file.weather, env),
            shelly=_shelly(file.shelly, env),
            dnd=_dnd(file.dnd),
            memory=file.memory,
            reflexes=_reflexes(file.reflexes),
            bash=_bash(path, file.bash),
        )
        config.turns()  # eksik ya da hatta karşılığı olmayan akıbet açılışta görünsün (§5.3)
        for allowed in config.system_role.values():
            system_table(allowed)  # onay gerektiren etki açılışta görünsün (§10.2)
    except (
        OSError,
        yaml.YAMLError,
        ValidationError,
        ModelConfigError,
        ReflexConfigError,
        SystemRoleConfigError,
        TurnConfigError,
    ) as e:
        raise ConfigError(str(e)) from e
    return config


def load_models(path: Path, env: Mapping[str, str]) -> ModelRegistry:
    """YAML'ın `models` bölümünden depo; etkin model ortamdan seçilir (§8.9)."""
    if ACTIVE_MODEL_ENV not in env:
        raise ModelConfigError(f"{ACTIVE_MODEL_ENV} is not set")
    raw = _read(path)
    return ModelRegistry(
        _records.validate_python(raw.get("models", {})), env[ACTIVE_MODEL_ENV], env
    )


def storage_path(path: Path) -> Path:
    """YAML'ın `storage` bölümünden veritabanı dosyası (§11.6); model gerekmez."""
    try:
        return _relative(path, StorageConfig.model_validate(_read(path).get("storage")).path)
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise ConfigError(str(e)) from e


def speaker_url(path: Path) -> str:
    """YAML'ın `speaker` bölümünden konuşmacı servisinin adresi; kurulum komutu için, model
    gerekmez."""
    try:
        section = _read(path).get("speaker")
        if section is None:
            raise ConfigError(f"{path}: no speaker section")
        return SpeakerConfig.model_validate(section).url
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise ConfigError(str(e)) from e


def channel_url(path: Path) -> str:
    """YAML'ın `channel` bölümünden yerel HTTP adresi; kontrol komutları için, model
    gerekmez."""
    try:
        channel = ChannelConfig.model_validate(_read(path).get("channel"))
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise ConfigError(str(e)) from e
    host = "127.0.0.1" if channel.hosts[0] in ("0.0.0.0", "::") else channel.hosts[0]
    return f"http://{host}:{channel.port}"
