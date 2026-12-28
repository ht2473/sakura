/**
 * Settings Screen — все настройки телефона, голос/только текст, Яндекс.Музыка,
 * пульт питания, оформление, профиль Сакуры и защищённый канал Noise.
 */

import * as Haptics from 'expo-haptics';
import {
  CheckCircle2,
  Disc3,
  KeyRound,
  Link2,
  Lock,
  Palette,
  ShieldAlert,
  Smartphone,
  Trash2,
  UserCheck,
  Volume2,
  VolumeX,
} from 'lucide-react-native';
import React, { useEffect, useState } from 'react';
import {
  ActivityIndicator,
  Alert,
  AppState,
  KeyboardAvoidingView,
  PermissionsAndroid,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Switch,
  Text,
  TextInput,
  View,
} from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import {
  configurePhoneActions,
  configurePhoneFolder,
  configurePhoneSteps,
  configureTrustedCalls,
  isBackgroundServiceRunning,
  isIgnoringBatteryOptimizations,
  requestIgnoreBatteryOptimizations,
  showPopupNotification,
  startWatchBackgroundService,
  stopWatchBackgroundService,
} from '../../../modules/sakura-wake';
import { normalizeWords } from '../../api/secure/pairing';
import { GlassCard } from '../../components/ui/GlassCard';
import { SakuraColors } from '../../constants/colors';
import { SakuraFonts, TABULAR_NUMS } from '../../constants/fonts';
import {
  DEFAULT_SERVER_URL,
  DEFAULT_WS_TOKEN,
  useConnectionStore,
} from '../../stores/useConnectionStore';
import { useMusicStore } from '../../stores/useMusicStore';
import {
  ACCENT_THEMES,
  AccentThemeId,
  DEFAULT_YANDEX_TOKEN,
  usePhoneSettingsStore,
} from '../../stores/usePhoneSettingsStore';
import { useProfileStore } from '../../stores/useProfileStore';

const TTS_SPEEDS = [0.9, 1.0, 1.15, 1.3];
const MIC_ROUTES: { id: 'auto' | 'watch' | 'pc' | 'phone'; label: string }[] = [
  { id: 'auto', label: 'Авто (присутствие)' },
  { id: 'watch', label: 'Часы' },
  { id: 'pc', label: 'Игровой ПК' },
  { id: 'phone', label: 'Телефон' },
];

export default function SettingsScreen() {
  const {
    linkState,
    linkInfo,
    serverUrl,
    token,
    deviceId,
    deviceFp,
    serverFp,
    isPaired,
    isPairing,
    error: connError,
    connect,
    pairDevice,
    disconnect,
    resetPairing,
    reset,
  } = useConnectionStore();

  const { profile, fetchProfile, updateProfile } = useProfileStore();
  const settings = usePhoneSettingsStore();
  const { account: ymAccount, cachedMap, loadCache, clearCache, verifyAccount } = useMusicStore();

  const cachedEntries = Object.values(cachedMap);
  const cachedTotalMb = (
    cachedEntries.reduce((acc, e) => acc + (e.sizeBytes || 0), 0) /
    (1024 * 1024)
  ).toFixed(1);

  useEffect(() => {
    void loadCache();
  }, [loadCache]);

  const [urlOverride, setUrlOverride] = useState<string | null>(null);
  const [tokenOverride, setTokenOverride] = useState<string | null>(null);
  const [ymTokenOverride, setYmTokenOverride] = useState<string | null>(null);
  const [ymStatus, setYmStatus] = useState<string | null>(null);
  const [ymChecking, setYmChecking] = useState(false);

  const [pairInput, setPairInput] = useState('');
  const [pairSuccess, setPairSuccess] = useState<string | null>(null);
  const [pairError, setPairError] = useState<string | null>(null);
  const [batteryUnrestricted, setBatteryUnrestricted] = useState<boolean>(() =>
    Platform.OS === 'android' ? isIgnoringBatteryOptimizations() : true
  );
  const [bgServiceActive, setBgServiceActive] = useState<boolean>(() =>
    Platform.OS === 'android' ? isBackgroundServiceRunning() : false
  );

  useEffect(() => {
    if (Platform.OS !== 'android') return;
    const refresh = () => {
      setBatteryUnrestricted(isIgnoringBatteryOptimizations());
      setBgServiceActive(isBackgroundServiceRunning());
      if (settings.directCallsEnabled) {
        void PermissionsAndroid.check(PermissionsAndroid.PERMISSIONS.CALL_PHONE)
          .then(granted => {
            if (!granted) return usePhoneSettingsStore.getState().update({ directCallsEnabled: false });
          })
          .catch(() => {});
      }
    };
    refresh();
    const sub = AppState.addEventListener('change', (s) => {
      if (s === 'active') refresh();
    });
    return () => sub.remove();
  }, [settings.directCallsEnabled]);

  const inputUrl = urlOverride ?? (serverUrl || DEFAULT_SERVER_URL);
  const inputToken = tokenOverride ?? (token || DEFAULT_WS_TOKEN);
  const inputYmToken = ymTokenOverride ?? (settings.yandexToken || DEFAULT_YANDEX_TOKEN);
  const accent = ACCENT_THEMES[settings.accentTheme].accent;

  useEffect(() => {
    if (linkState === 'connected') {
      void fetchProfile();
    }
  }, [linkState, fetchProfile]);

  const hapticTap = () => {
    if (!settings.hapticsEnabled) return;
    try {
      void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light);
    } catch {}
  };

  const toggleSetting = (key: keyof typeof settings, value: boolean) => {
    hapticTap();
    void settings.update({ [key]: value } as any);
  };

  const toggleDirectCalls = (enabled: boolean) => {
    if (!enabled) {
      toggleSetting('directCallsEnabled', false);
      return;
    }
    Alert.alert(
      'Звонки из Сакуры',
      'Только для мобильных номеров +7 9… из контактов. Перед каждым вызовом Сакура покажет имя и номер и попросит подтверждение кнопкой или голосом. Остальные номера откроются в приложении «Телефон». Возможна плата по тарифу.',
      [
        { text: 'Отмена', style: 'cancel' },
        { text: 'Продолжить', onPress: async () => {
          try {
            const result = await PermissionsAndroid.request(PermissionsAndroid.PERMISSIONS.CALL_PHONE);
            if (result === PermissionsAndroid.RESULTS.GRANTED) {
              toggleSetting('directCallsEnabled', true);
              return;
            }
          } catch {}
          Alert.alert('Прямые звонки выключены', 'Доступ к звонкам можно разрешить в настройках Android.');
        } },
      ]
    );
  };

  const handleCheckYandex = async () => {
    hapticTap();
    setYmChecking(true);
    setYmStatus(null);
    await settings.update({ yandexToken: inputYmToken.trim() });
    try {
      const acc = await verifyAccount(inputYmToken.trim());
      setYmStatus(
        `${acc.displayName} (${acc.login}) · ${acc.hasPlus ? 'Плюс активен' : 'без Плюса'}`
      );
    } catch (e: any) {
      setYmStatus(`Ошибка: ${e?.message || 'не удалось проверить'}`);
    } finally {
      setYmChecking(false);
    }
  };

  const wordCount = pairInput.trim().toLowerCase().startsWith('sakura-pair://')
    ? 8
    : normalizeWords(pairInput).split(' ').filter(Boolean).length;

  const handlePair = async () => {
    setPairError(null);
    setPairSuccess(null);
    if (!pairInput.trim()) {
      setPairError('Вставьте 8 слов или QR-ссылку sakura-pair://1 из /pair');
      return;
    }
    hapticTap();
    try {
      await pairDevice(pairInput, inputUrl);
      setPairInput('');
      setPairSuccess('Устройство спарено и подключено по Noise IK');
    } catch (e: any) {
      setPairError(e?.message || 'Ошибка спаривания');
    }
  };

  const handleResetPairing = () => {
    if (Platform.OS === 'web') {
      void resetPairing();
      return;
    }
    Alert.alert('Сбросить ключи Noise?', 'После сброса потребуется новый /pair в Telegram.', [
      { text: 'Отмена', style: 'cancel' },
      { text: 'Сбросить', style: 'destructive', onPress: () => void resetPairing() },
    ]);
  };

  const handleResetAll = () => {
    if (Platform.OS === 'web') {
      void reset();
      void settings.resetDefaults();
      setUrlOverride(null);
      setTokenOverride(null);
      setYmTokenOverride(null);
      return;
    }
    Alert.alert('Сбросить все настройки', 'Удалить ключи спаривания и сбросить параметры телефона?', [
      { text: 'Отмена', style: 'cancel' },
      {
        text: 'Сбросить',
        style: 'destructive',
        onPress: () => {
          void reset();
          void settings.resetDefaults();
          setUrlOverride(null);
          setTokenOverride(null);
          setYmTokenOverride(null);
        },
      },
    ]);
  };

  const statusColor =
    linkState === 'connected'
      ? SakuraColors.online
      : linkState === 'connecting'
      ? SakuraColors.gold
      : linkState === 'pairing_required'
      ? accent
      : SakuraColors.error;

  const statusText =
    linkState === 'connected'
      ? linkInfo.secure
        ? 'Noise IK · Защищено'
        : 'Подключено (WSS)'
      : linkState === 'connecting'
      ? 'Рукопожатие…'
      : linkState === 'pairing_required'
      ? 'Нужен /pair'
      : 'Отключено';

  const renderToggle = (
    label: string,
    sub: string,
    value: boolean,
    onChange: (v: boolean) => void
  ) => (
    <View style={styles.toggleRow}>
      <View style={styles.toggleMeta}>
        <Text style={styles.toggleLabel}>{label}</Text>
        <Text style={styles.toggleSub}>{sub}</Text>
      </View>
      <Switch
        value={value}
        onValueChange={onChange}
        trackColor={{ false: '#2a2238', true: accent + '88' }}
        thumbColor={value ? accent : '#9b8fa8'}
      />
    </View>
  );

  return (
    <SafeAreaView style={styles.safeArea} edges={['top']}>
      <KeyboardAvoidingView
        behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
        style={styles.keyboardView}>
        <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={styles.scrollContent}>
          <Text style={styles.screenTitle}>Настройки телефона</Text>

          {/* 1. Голос и режим ответов (Голос / Только текст) */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              {settings.voiceRepliesEnabled ? (
                <Volume2 size={17} color={accent} />
              ) : (
                <VolumeX size={17} color={SakuraColors.inkDim} />
              )}
              <Text style={styles.sectionTitle}>Голос и ответы</Text>
            </View>

            {renderToggle(
              'Голосовые ответы (TTS)',
              settings.voiceRepliesEnabled
                ? 'Сакура отвечает текстом и голосом'
                : 'Режим «Только текст» (без звука и синтеза речи)',
              settings.voiceRepliesEnabled,
              (v) => toggleSetting('voiceRepliesEnabled', v)
            )}

            {renderToggle(
              'Вейк-ворд «Сакура» (Hands-Free)',
              'Оффлайн-распознавание слова «Сакура» с автозаписью команды в APK',
              settings.wake_word_enabled,
              (v) => {
                hapticTap();
                void settings.update({ wake_word_enabled: v, handsFreeMode: v });
              }
            )}

            {renderToggle(
              'Жест с Galaxy Watch 4',
              'Тихое пробуждение Сакуры двойным щипком или «Постучать» по Bluetooth',
              settings.watch_gesture_enabled,
              (v) => toggleSetting('watch_gesture_enabled', v)
            )}

            {settings.watch_gesture_enabled && (
              <View style={styles.speedRow}>
                <Text style={styles.toggleLabel}>Режим роутинга микрофона</Text>
                <View style={styles.chipsRow}>
                  {MIC_ROUTES.map((item) => {
                    const active = settings.mic_routing_mode === item.id;
                    return (
                      <Pressable
                        key={item.id}
                        style={[
                          styles.chip,
                          active && { backgroundColor: accent + '26', borderColor: accent },
                        ]}
                        onPress={() => {
                          hapticTap();
                          void settings.update({
                            mic_routing_mode: item.id,
                            watch_gesture_target: item.id,
                          });
                        }}>
                        <Text style={[styles.chipText, active && { color: accent }]}>
                          {item.label}
                        </Text>
                      </Pressable>
                    );
                  })}
                </View>
              </View>
            )}

            {Platform.OS === 'android' &&
              renderToggle(
                'NFC-касание часов к A34',
                'Быстрый обмен с часами при поднесении к телефону (не мешает Mir Pay)',
                settings.watchNfcReaderEnabled,
                (v) => toggleSetting('watchNfcReaderEnabled', v)
              )}

            {renderToggle(
              'Приглушать музыку при ответе',
              'Плавно снижать громкость Яндекса, когда Сакура говорит',
              settings.duckMusicOnVoice,
              (v) => toggleSetting('duckMusicOnVoice', v)
            )}

            {renderToggle(
              'Быстрые подсказки в чате',
              'Чипы быстрых фраз над строкой ввода',
              settings.showQuickPrompts,
              (v) => toggleSetting('showQuickPrompts', v)
            )}

            <View style={styles.speedRow}>
              <Text style={styles.toggleLabel}>Скорость речи</Text>
              <View style={styles.chipsRow}>
                {TTS_SPEEDS.map((sp) => {
                  const active = settings.ttsSpeed === sp;
                  return (
                    <Pressable
                      key={sp}
                      style={[
                        styles.chip,
                        active && { backgroundColor: accent + '26', borderColor: accent },
                      ]}
                      onPress={() => {
                        hapticTap();
                        void settings.update({ ttsSpeed: sp });
                      }}>
                      <Text style={[styles.chipText, active && { color: accent }]}>{sp}x</Text>
                    </Pressable>
                  );
                })}
              </View>
            </View>
          </GlassCard>

          {/* 2. Яндекс.Музыка */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              <Disc3 size={17} color="#FFCC00" />
              <Text style={styles.sectionTitle}>Яндекс.Музыка</Text>
            </View>

            <Text style={styles.fieldLabel}>OAuth токен (YANDEX_MUSIC_TOKEN)</Text>
            <TextInput
              style={styles.input}
              placeholder="y0__..."
              placeholderTextColor={SakuraColors.textMuted}
              value={inputYmToken}
              onChangeText={(v) => setYmTokenOverride(v)}
              secureTextEntry
              autoCapitalize="none"
              autoCorrect={false}
            />

            {ymStatus || ymAccount ? (
              <Text style={styles.ymInfoText}>
                {ymStatus ||
                  `${ymAccount?.displayName} · ${ymAccount?.hasPlus ? 'Плюс активен' : 'без Плюса'}`}
              </Text>
            ) : null}

            <Pressable
              style={({ pressed }) => [
                styles.ymCheckBtn,
                pressed && styles.pressed,
              ]}
              onPress={handleCheckYandex}
              disabled={ymChecking}>
              {ymChecking ? (
                <ActivityIndicator size="small" color="#14101c" />
              ) : (
                <Text style={styles.ymCheckText}>Сохранить и проверить токен</Text>
              )}
            </Pressable>

            {renderToggle(
              'Высокое качество (320 кбит/с)',
              'Для мобильного интернета можно отключить ради экономии трафика',
              settings.yandexHighQuality,
              (v) => toggleSetting('yandexHighQuality', v)
            )}

            {renderToggle(
              'Кэшировать только при лайке',
              'Автозагрузка обычных треков отключена — сохраняются лишь отмеченные ❤',
              settings.autoCacheLikedOnly,
              (v) => toggleSetting('autoCacheLikedOnly', v)
            )}

            <View style={styles.toggleRow}>
              <View style={styles.toggleMeta}>
                <Text style={styles.toggleLabel}>Оффлайн-кэш треков</Text>
                <Text style={styles.toggleSub}>
                  Сохранено: {cachedEntries.length} шт. ({cachedTotalMb} МБ)
                </Text>
              </View>
              <Pressable
                disabled={cachedEntries.length === 0}
                onPress={() => {
                  hapticTap();
                  void clearCache();
                }}
                style={({ pressed }) => [
                  styles.chip,
                  cachedEntries.length === 0 && { opacity: 0.4 },
                  pressed && styles.pressed,
                ]}>
                <Text style={styles.chipText}>Очистить</Text>
              </Pressable>
            </View>
          </GlassCard>

          {/* 3. Телефон, пульт и система */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              <Smartphone size={17} color={SakuraColors.cyan} />
              <Text style={styles.sectionTitle}>Фичи телефона и Пульт</Text>
            </View>

            {renderToggle(
              'Спрашивать перед выключением ПК',
              settings.confirmPowerActions
                ? 'Показывать подтверждение при нажатии питания в Пульте'
                : 'Отключено: кнопки Пульта срабатывают мгновенно без вопросов',
              settings.confirmPowerActions,
              (v) => toggleSetting('confirmPowerActions', v)
            )}

            {renderToggle(
              'Передавать заряд и Wi-Fi на ПК',
              'Сакура на компьютере будет видеть батарею телефона',
              settings.telemetryEnabled,
              (v) => toggleSetting('telemetryEnabled', v)
            )}

            {renderToggle(
              'Тактильный отклик (Haptics)',
              'Вибрация при нажатии кнопок Пульта, микрофона и таймера',
              settings.hapticsEnabled,
              (v) => toggleSetting('hapticsEnabled', v)
            )}

            {renderToggle(
              'Не гасить экран в диалоге',
              'Удобно на столе или в держателе машины',
              settings.keepScreenAwake,
              (v) => toggleSetting('keepScreenAwake', v)
            )}

            {renderToggle(
              'Уведомления Сакуры',
              'Всплывающие напоминания, брифинги и ответы в фоне',
              settings.notificationsEnabled,
              (v) => toggleSetting('notificationsEnabled', v)
            )}
            {Platform.OS === 'android' && (
              <>
                <Text style={styles.toggleLabel}>Быстрые действия</Text>
                <Text style={styles.toggleSub}>
                  Только на разблокированном телефоне, если действие также разрешено в /autonomy.
                  Запуск выбранных приложений доступен, пока Сакура на экране.
                </Text>
                <Pressable
                  style={({ pressed }) => [styles.secondaryActionBtn, pressed && styles.pressed]}
                  onPress={() => {
                    hapticTap();
                    if (!configurePhoneActions()) {
                      Alert.alert('Быстрые действия недоступны', 'Обновите приложение на телефоне.');
                    }
                  }}>
                  <Text style={styles.secondaryActionText}>Выбрать действия без подтверждения</Text>
                </Pressable>
                <Text style={styles.toggleLabel}>Шаг в приложении</Text>
                <Text style={styles.toggleSub}>
                  Только на Android 13 и новее. Для одного шага в YouTube или Википедии
                  нужно подтвердить запрос и нажать системную кнопку в самом приложении.
                </Text>
                <Pressable
                  style={({ pressed }) => [styles.secondaryActionBtn, pressed && styles.pressed]}
                  onPress={() => {
                    hapticTap();
                    if (!configurePhoneSteps()) {
                      Alert.alert('Шаг недоступен', 'Проверьте версию Android и обновите Сакуру.');
                    }
                  }}>
                  <Text style={styles.secondaryActionText}>Настроить шаг в приложении</Text>
                </Pressable>
                <Text style={styles.toggleLabel}>Документы</Text>
                <Text style={styles.toggleSub}>
                  Поиск в выбранной папке и подпапках запускается только по вашему нажатию.
                  Можно обойтись разовым выбором файлов.
                </Text>
                <Pressable
                  style={({ pressed }) => [styles.secondaryActionBtn, pressed && styles.pressed]}
                  onPress={() => {
                    hapticTap();
                    if (!configurePhoneFolder()) {
                      Alert.alert('Выбор папки недоступен', 'Разблокируйте телефон и проверьте версию приложения.');
                    }
                  }}>
                  <Text style={styles.secondaryActionText}>Папка для поиска документов</Text>
                </Pressable>
                {renderToggle(
                  'Звонки из Сакуры',
                  'Для контактов с номером +7 9… после подтверждения. Системное разрешение можно отозвать в настройках Android.',
                  settings.directCallsEnabled,
                  toggleDirectCalls
                )}
                {settings.directCallsEnabled && (
                  <>
                    <Text style={styles.toggleSub}>
                      Отметьте быстрый показ номера при подтверждении звонка. В доверенных контактах
                      можно привязать «маме» к выбранному номеру и проверить голос без звонка.
                      Если найдено несколько мобильных номеров, нажмите «Выбрать голосом» и скажите «Выбираю второй».
                      После проверки можно включить «Набирай» с четырьмя цифрами кода для этого номера.
                      Каждый звонок требует подтверждения кнопкой или голосом.
                    </Text>
                    <Pressable
                      style={({ pressed }) => [styles.secondaryActionBtn, pressed && styles.pressed]}
                      onPress={() => {
                        hapticTap();
                        if (!configureTrustedCalls()) {
                          Alert.alert('Контакты недоступны', 'Разблокируйте телефон и проверьте версию приложения.');
                        }
                      }}>
                      <Text style={styles.secondaryActionText}>Доверенные контакты</Text>
                    </Pressable>
                  </>
                )}
                <View style={styles.toggleRow}>
                  <View style={styles.toggleMeta}>
                    <Text style={styles.toggleLabel}>Фоновый канал 24/7 (Часы + VPS)</Text>
                    <Text style={styles.toggleSub}>
                      {bgServiceActive
                        ? 'Активен · принимает команды с Galaxy Watch 4 даже при выключенном экране'
                        : 'Остановлен · включите для фоновой связи с часами'}
                    </Text>
                  </View>
                  <Switch
                    value={bgServiceActive}
                    onValueChange={(v) => {
                      hapticTap();
                      if (v) {
                        startWatchBackgroundService();
                        setBgServiceActive(true);
                      } else {
                        stopWatchBackgroundService();
                        setBgServiceActive(false);
                      }
                    }}
                    trackColor={{ false: '#2A223D', true: accent + '66' }}
                    thumbColor={bgServiceActive ? accent : '#8A7FA0'}
                  />
                </View>

                <View style={styles.toggleRow}>
                  <View style={styles.toggleMeta}>
                    <Text style={styles.toggleLabel}>Защита от сна Samsung (One UI)</Text>
                    <Text
                      style={[
                        styles.toggleSub,
                        { color: batteryUnrestricted ? SakuraColors.online : SakuraColors.warn },
                      ]}>
                      {batteryUnrestricted
                        ? 'Ограничения батареи сняты · режим 24/7 активен'
                        : 'Включена оптимизация батареи — One UI может усыплять связь'}
                    </Text>
                  </View>
                </View>

                {!batteryUnrestricted && (
                  <Pressable
                    style={({ pressed }) => [
                      styles.secondaryActionBtn,
                      {
                        borderColor: SakuraColors.warn + '88',
                        backgroundColor: SakuraColors.warnSoft,
                        marginTop: 2,
                      },
                      pressed && styles.pressed,
                    ]}
                    onPress={() => {
                      hapticTap();
                      requestIgnoreBatteryOptimizations();
                    }}>
                    <Text style={[styles.secondaryActionText, { color: SakuraColors.warn }]}>
                      Снять ограничения батареи Samsung (24/7)
                    </Text>
                  </Pressable>
                )}

                <Pressable
                  style={({ pressed }) => [
                    styles.secondaryActionBtn,
                    { marginTop: 4 },
                    pressed && styles.pressed,
                  ]}
                  onPress={async () => {
                    hapticTap();
                    if (Number(Platform.Version) >= 33) {
                      await PermissionsAndroid.request(
                        PermissionsAndroid.PERMISSIONS.POST_NOTIFICATIONS
                      ).catch(() => {});
                    }
                    const ok = showPopupNotification(
                      'Сакура',
                      'Всплывающие уведомления настроены и работают ✨',
                      '(tabs)/chat',
                      'sakura_test_popup'
                    );
                    if (!ok) {
                      Alert.alert(
                        'Разрешение не выдано',
                        'Разрешите уведомления в настройках Android для Sakura Mobile.'
                      );
                    }
                  }}>
                  <Text style={styles.secondaryActionText}>Проверить всплывающее уведомление</Text>
                </Pressable>
              </>
            )}
          </GlassCard>

          {/* 4. Оформление (Акцент) */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              <Palette size={17} color={accent} />
              <Text style={styles.sectionTitle}>Акцент темы</Text>
            </View>
            <View style={styles.themeRow}>
              {(Object.keys(ACCENT_THEMES) as AccentThemeId[]).map((id) => {
                const t = ACCENT_THEMES[id];
                const active = settings.accentTheme === id;
                return (
                  <Pressable
                    key={id}
                    style={[
                      styles.themeChip,
                      active && { borderColor: t.accent, backgroundColor: t.soft },
                    ]}
                    onPress={() => {
                      hapticTap();
                      void settings.update({ accentTheme: id });
                    }}>
                    <View style={[styles.themeDot, { backgroundColor: t.accent }]} />
                    <Text style={[styles.themeName, active && { color: SakuraColors.ink }]}>
                      {t.name}
                    </Text>
                  </Pressable>
                );
              })}
            </View>
          </GlassCard>

          {/* 5. Профиль Сакуры (Сервер) */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              <UserCheck size={17} color={SakuraColors.pinkLight} />
              <Text style={styles.sectionTitle}>Характер и обращение (сервер)</Text>
            </View>

            <View style={styles.speedRow}>
              <Text style={styles.toggleLabel}>Обращение</Text>
              <View style={styles.chipsRow}>
                {['ты', 'вы'].map((addr) => {
                  const active = (profile?.address_as || 'ты') === addr;
                  return (
                    <Pressable
                      key={addr}
                      style={[
                        styles.chip,
                        active && { backgroundColor: accent + '26', borderColor: accent },
                      ]}
                      onPress={() => {
                        hapticTap();
                        void updateProfile({ address_as: addr });
                      }}>
                      <Text style={[styles.chipText, active && { color: accent }]}>{addr}</Text>
                    </Pressable>
                  );
                })}
              </View>
            </View>

            <View style={styles.fpRow}>
              <Text style={styles.fpLabel}>Голос TTS:</Text>
              <Text style={styles.fpValue}>{profile?.voice || 'Leda'}</Text>
            </View>
            <View style={styles.fpRow}>
              <Text style={styles.fpLabel}>Тон:</Text>
              <Text style={styles.fpValue}>{profile?.tone || 'calm'}</Text>
            </View>
            <View style={styles.fpRow}>
              <Text style={styles.fpLabel}>Тихие часы:</Text>
              <Text style={styles.fpValue}>{profile?.quiet_hours || 'Не заданы'}</Text>
            </View>
          </GlassCard>

          {/* 6. Защищённый канал Noise (securechannel/1) */}
          <GlassCard style={styles.card} accent={isPaired ? 'cyan' : 'pink'}>
            <View style={styles.headerRow}>
              <View style={styles.titleRow}>
                <Lock size={16} color={isPaired ? SakuraColors.online : accent} />
                <Text style={styles.sectionTitle}>Защищённый канал</Text>
              </View>
              <View style={[styles.statusBadge, { borderColor: statusColor + '66' }]}>
                <View style={[styles.statusDot, { backgroundColor: statusColor }]} />
                <Text style={[styles.statusText, { color: statusColor }]}>{statusText}</Text>
              </View>
            </View>

            {isPaired ? (
              <View style={styles.pairedBox}>
                <View style={styles.fpRow}>
                  <Text style={styles.fpLabel}>Устройство:</Text>
                  <Text style={styles.fpValue}>{deviceId}</Text>
                </View>
                {deviceFp ? (
                  <View style={styles.fpRow}>
                    <Text style={styles.fpLabel}>Ключ телефона:</Text>
                    <Text style={styles.fpMono}>{deviceFp}</Text>
                  </View>
                ) : null}
                {serverFp ? (
                  <View style={styles.fpRow}>
                    <Text style={styles.fpLabel}>Ключ сервера:</Text>
                    <Text style={styles.fpMono}>{serverFp}</Text>
                  </View>
                ) : null}
                {linkInfo.master === false && (
                  <View style={styles.warnBox}>
                    <ShieldAlert size={14} color={SakuraColors.warn} />
                    <Text style={styles.warnText}>
                      Устройство «{deviceId}» не в MASTER_DEVICES на сервере.
                    </Text>
                  </View>
                )}
              </View>
            ) : (
              <Text style={styles.hintText}>
                Отправь <Text style={{ color: accent, fontWeight: '700' }}>/pair</Text> Сакуре в
                Telegram и вставь сюда 8 слов или ссылку <Text style={{ color: accent }}>sakura-pair://1…</Text>
              </Text>
            )}

            <View style={styles.pairLabelRow}>
              <Text style={styles.fieldLabel}>
                {isPaired ? 'Переспарить устройство' : '8 слов или QR-ссылка'}
              </Text>
              {!pairInput.trim().toLowerCase().startsWith('sakura-pair://') &&
                pairInput.trim().length > 0 && (
                  <Text
                    style={[
                      styles.wordCounter,
                      wordCount === 8 && { color: SakuraColors.online },
                    ]}>
                    {wordCount}/8 слов
                  </Text>
                )}
            </View>

            <TextInput
              style={styles.inputMultiline}
              placeholder="8 слов из Telegram или sakura-pair://1?..."
              placeholderTextColor={SakuraColors.textMuted}
              value={pairInput}
              onChangeText={setPairInput}
              multiline
              autoCapitalize="none"
              autoCorrect={false}
            />

            {pairError || connError ? (
              <Text style={styles.errorText}>{pairError || connError}</Text>
            ) : null}
            {pairSuccess ? (
              <View style={styles.successRow}>
                <CheckCircle2 size={14} color={SakuraColors.online} />
                <Text style={styles.successText}>{pairSuccess}</Text>
              </View>
            ) : null}

            <View style={styles.buttonRow}>
              <Pressable
                style={({ pressed }) => [
                  styles.primaryButton,
                  { backgroundColor: accent, shadowColor: accent },
                  isPairing && { opacity: 0.7 },
                  pressed && styles.pressed,
                ]}
                onPress={handlePair}
                disabled={isPairing}>
                {isPairing ? (
                  <ActivityIndicator size="small" color="#fff" />
                ) : (
                  <>
                    <KeyRound size={15} color="#fff" />
                    <Text style={styles.primaryButtonText}>
                      {isPaired ? 'Обновить пару' : 'Спарить (Noise)'}
                    </Text>
                  </>
                )}
              </Pressable>

              {isPaired && (
                <Pressable
                  style={({ pressed }) => [styles.iconBtnDanger, pressed && styles.pressed]}
                  onPress={handleResetPairing}>
                  <Trash2 size={16} color={SakuraColors.error} />
                </Pressable>
              )}
            </View>
          </GlassCard>

          {/* 7. Сервер */}
          <GlassCard style={styles.card}>
            <View style={styles.titleRow}>
              <Link2 size={16} color={SakuraColors.cyan} />
              <Text style={styles.sectionTitle}>Адрес сервера (VPS)</Text>
            </View>
            <TextInput
              style={styles.input}
              placeholder="wss://sub.kizune-ryoiki.ru/ws-..."
              placeholderTextColor={SakuraColors.textMuted}
              value={inputUrl}
              onChangeText={setUrlOverride}
              autoCapitalize="none"
              autoCorrect={false}
            />
            <View style={styles.buttonRow}>
              <Pressable
                style={({ pressed }) => [styles.secondaryActionBtn, pressed && styles.pressed]}
                onPress={() => {
                  hapticTap();
                  void connect(inputUrl, inputToken);
                }}>
                <Text style={styles.secondaryActionText}>
                  {linkState === 'connected' ? 'Переподключить' : 'Подключиться'}
                </Text>
              </Pressable>
              {linkState === 'connected' && (
                <Pressable
                  style={({ pressed }) => [styles.secondaryButton, pressed && styles.pressed]}
                  onPress={disconnect}>
                  <Text style={styles.secondaryButtonText}>Отключить</Text>
                </Pressable>
              )}
            </View>

            <Pressable
              style={({ pressed }) => [styles.dangerButton, pressed && styles.pressed]}
              onPress={handleResetAll}>
              <Text style={styles.dangerButtonText}>Сбросить все настройки и ключи</Text>
            </Pressable>
          </GlassCard>
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safeArea: {
    flex: 1,
    backgroundColor: 'transparent',
  },
  keyboardView: {
    flex: 1,
  },
  scrollContent: {
    padding: 14,
    paddingBottom: 40,
    gap: 14,
  },
  screenTitle: {
    fontSize: 22,
    fontWeight: '800',
    color: SakuraColors.ink,
    paddingHorizontal: 4,
    marginBottom: 2,
  },
  card: {
    gap: 12,
  },
  headerRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    gap: 8,
  },
  titleRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  sectionTitle: {
    fontSize: 15,
    fontWeight: '700',
    color: SakuraColors.ink,
  },
  toggleRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 12,
    paddingVertical: 4,
    borderTopWidth: 1,
    borderTopColor: 'rgba(255,255,255,0.04)',
  },
  toggleMeta: {
    flex: 1,
    gap: 2,
  },
  toggleLabel: {
    fontSize: 14,
    fontWeight: '600',
    color: SakuraColors.ink,
  },
  toggleSub: {
    fontSize: 11.5,
    color: SakuraColors.inkDim,
    lineHeight: 15,
  },
  speedRow: {
    flexDirection: 'column',
    alignItems: 'stretch',
    gap: 8,
    paddingTop: 8,
    borderTopWidth: 1,
    borderTopColor: 'rgba(255,255,255,0.05)',
  },
  chipsRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 7,
  },
  chip: {
    paddingHorizontal: 12,
    paddingVertical: 6.5,
    borderRadius: 999,
    backgroundColor: SakuraColors.panel2,
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  chipText: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 12,
    color: SakuraColors.inkDim,
    ...TABULAR_NUMS,
  },
  themeRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
  },
  themeChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 7,
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: 12,
    backgroundColor: SakuraColors.panel2,
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  themeDot: {
    width: 10,
    height: 10,
    borderRadius: 5,
  },
  themeName: {
    fontFamily: SakuraFonts.sansSemi,
    fontSize: 12.5,
    color: SakuraColors.inkDim,
  },
  ymInfoText: {
    fontFamily: SakuraFonts.sansSemi,
    fontSize: 12,
    color: SakuraColors.online,
  },
  ymCheckBtn: {
    backgroundColor: '#FFDB4D',
    borderRadius: 12,
    paddingVertical: 10,
    alignItems: 'center',
  },
  ymCheckText: {
    fontFamily: SakuraFonts.sansBold,
    color: '#14101c',
    fontSize: 13.5,
  },
  statusBadge: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingHorizontal: 9,
    paddingVertical: 3,
    borderRadius: 999,
    borderWidth: 1,
    gap: 6,
  },
  statusDot: {
    width: 6,
    height: 6,
    borderRadius: 3,
  },
  statusText: {
    fontSize: 11,
    fontWeight: '700',
  },
  hintText: {
    fontSize: 12.5,
    color: SakuraColors.inkDim,
    lineHeight: 18,
  },
  pairedBox: {
    backgroundColor: SakuraColors.panel2,
    borderRadius: 14,
    padding: 12,
    gap: 5,
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  fpRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    paddingVertical: 2,
  },
  fpLabel: {
    fontSize: 12.5,
    color: SakuraColors.inkDim,
  },
  fpValue: {
    fontSize: 12.5,
    fontWeight: '600',
    color: SakuraColors.ink,
  },
  fpMono: {
    fontSize: 12,
    fontWeight: '600',
    color: SakuraColors.cyan,
    fontFamily: Platform.OS === 'ios' ? 'Menlo' : 'monospace',
  },
  warnBox: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    marginTop: 4,
    padding: 8,
    borderRadius: 10,
    backgroundColor: SakuraColors.warnSoft,
  },
  warnText: {
    flex: 1,
    fontSize: 11.5,
    color: SakuraColors.warn,
  },
  pairLabelRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
  },
  wordCounter: {
    fontSize: 11.5,
    fontWeight: '600',
    color: SakuraColors.warn,
  },
  fieldLabel: {
    fontSize: 12,
    fontWeight: '600',
    color: SakuraColors.inkDim,
  },
  input: {
    backgroundColor: SakuraColors.panel2,
    color: SakuraColors.ink,
    borderRadius: 12,
    paddingHorizontal: 13,
    paddingVertical: 10,
    fontSize: 13.5,
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  inputMultiline: {
    backgroundColor: SakuraColors.bgInput,
    color: '#FFFFFF',
    borderRadius: 14,
    paddingHorizontal: 13,
    paddingVertical: 11,
    fontSize: 13.5,
    minHeight: 58,
    textAlignVertical: 'top',
    borderWidth: 1.2,
    borderColor: SakuraColors.lineStrong,
  },
  errorText: {
    fontSize: 12,
    color: SakuraColors.error,
    fontWeight: '500',
  },
  successRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
  },
  successText: {
    fontSize: 12,
    color: SakuraColors.online,
    fontWeight: '600',
  },
  buttonRow: {
    flexDirection: 'row',
    gap: 8,
  },
  primaryButton: {
    flex: 1,
    flexDirection: 'row',
    gap: 8,
    borderRadius: 12,
    paddingVertical: 12,
    alignItems: 'center',
    justifyContent: 'center',
    shadowOffset: { width: 0, height: 3 },
    shadowOpacity: 0.4,
    shadowRadius: 8,
    elevation: 4,
  },
  primaryButtonText: {
    color: '#fff',
    fontSize: 14,
    fontWeight: '700',
  },
  iconBtnDanger: {
    width: 44,
    borderRadius: 12,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: SakuraColors.errorSoft,
    borderWidth: 1,
    borderColor: 'rgba(255, 92, 124, 0.35)',
  },
  secondaryActionBtn: {
    flex: 1,
    backgroundColor: SakuraColors.panel2,
    borderRadius: 12,
    paddingVertical: 11,
    alignItems: 'center',
    borderWidth: 1,
    borderColor: SakuraColors.borderFocus,
  },
  secondaryActionText: {
    color: SakuraColors.cyan,
    fontSize: 13.5,
    fontWeight: '700',
  },
  secondaryButton: {
    backgroundColor: SakuraColors.panel2,
    borderRadius: 12,
    paddingHorizontal: 16,
    paddingVertical: 11,
    alignItems: 'center',
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  secondaryButtonText: {
    color: SakuraColors.inkDim,
    fontSize: 13.5,
    fontWeight: '600',
  },
  dangerButton: {
    marginTop: 4,
    paddingVertical: 10,
    alignItems: 'center',
    borderRadius: 12,
    borderWidth: 1,
    borderColor: 'rgba(255, 92, 124, 0.3)',
    backgroundColor: SakuraColors.errorSoft,
  },
  dangerButtonText: {
    color: SakuraColors.error,
    fontSize: 13,
    fontWeight: '600',
  },
  pressed: {
    opacity: 0.8,
  },
});
