/**
 * Главный экран «Ядро Сакуры» — «Liquid Obsidian & Neural Sakura» (Sakura v1.0.0):
 * стеклянная верхняя консоль + экосистемные чипы (VPS • Noise E2E, ПК, Часы, Фон 24/7),
 * бесшовный 3D-Орб с живым audioLevel, карточка последнего ответа и пульсирующий Voice Dock.
 */

import * as Haptics from 'expo-haptics';
import { LinearGradient } from 'expo-linear-gradient';
import { useRouter } from 'expo-router';
import {
  Ear,
  KeyRound,
  Lock,
  Mic,
  Monitor,
  ShieldCheck,
  Volume2,
  VolumeX,
  Watch,
  WifiOff,
} from 'lucide-react-native';
import React, { useEffect, useState } from 'react';
import { AppState, Platform, Pressable, StyleSheet, Text, View } from 'react-native';
import Animated, {
  Easing,
  useAnimatedStyle,
  useSharedValue,
  withRepeat,
  withSequence,
  withSpring,
  withTiming,
} from 'react-native-reanimated';
import { SafeAreaView } from 'react-native-safe-area-context';
import {
  isBackgroundServiceRunning,
  isWatchBluetoothConnected,
} from '../../../modules/sakura-wake';
import { CoreVisualState, SakuraCore } from '../../components/core/SakuraCore';
import { SakuraLogo } from '../../components/core/SakuraLogo';
import { GlassCard } from '../../components/ui/GlassCard';
import { CORE_STATE_STYLE, SakuraColors } from '../../constants/colors';
import { SakuraFonts, TABULAR_NUMS } from '../../constants/fonts';
import { useVoiceRecorder } from '../../hooks/useVoiceRecorder';
import { useWakeControlStore } from '../../hooks/useWakeControlStore';
import { useChatStore } from '../../stores/useChatStore';
import { useConnectionStore } from '../../stores/useConnectionStore';
import { useDevicesStore } from '../../stores/useDevicesStore';
import { useMusicStore } from '../../stores/useMusicStore';
import { ACCENT_THEMES, usePhoneSettingsStore } from '../../stores/usePhoneSettingsStore';

export default function CoreHubScreen() {
  const router = useRouter();
  const linkState = useConnectionStore((s) => s.linkState);
  const linkInfo = useConnectionStore((s) => s.linkInfo);
  const initConnection = useConnectionStore((s) => s.init);
  const connect = useConnectionStore((s) => s.connect);
  const serverUrl = useConnectionStore((s) => s.serverUrl);
  const token = useConnectionStore((s) => s.token);

  const lastReply = useChatStore((s) => s.lastReply);
  const sakuraState = useChatStore((s) => s.sakuraState);
  const ttsAudioLevel = useChatStore((s) => s.ttsAudioLevel);
  const status = useChatStore((s) => s.status);
  const isSending = useChatStore((s) => s.isSending);
  const bindEvents = useChatStore((s) => s.bindEvents);

  const devices = useDevicesStore((s) => s.devices);
  const settings = usePhoneSettingsStore();
  const loadCache = useMusicStore((s) => s.loadCache);
  const { isRecording, micError, micAudioLevel, startRecording, stopAndSend } = useVoiceRecorder();
  const wakeStatus = useWakeControlStore((s) => s.wakeStatus);

  const [watchBt, setWatchBt] = useState(false);
  const [bg247, setBg247] = useState(false);

  const accent = ACCENT_THEMES[settings.accentTheme].accent;
  const isConnected = linkState === 'connected';
  const needsPairing = linkState === 'pairing_required';
  const visualState: CoreVisualState = isConnected
    ? isRecording
      ? 'listening'
      : sakuraState
    : 'offline';
  const stateTheme = CORE_STATE_STYLE[visualState];
  const activeAudioLevel =
    visualState === 'listening'
      ? micAudioLevel
      : visualState === 'speaking'
      ? ttsAudioLevel
      : 0;

  const pcDevice = devices.find((d) => d.id === 'pc') || devices.find((d) => d.kind === 'pc');
  const pcOnline = Boolean(pcDevice?.online);

  // Reanimated 4 PTT aura pulse & spring press
  const pulseScale = useSharedValue(1);
  const pulseOpacity = useSharedValue(0);
  const pttScale = useSharedValue(1);
  const isVoiceActive = visualState === 'listening' || visualState === 'speaking';

  useEffect(() => {
    void initConnection();
    bindEvents();
    void loadCache();
  }, [initConnection, bindEvents, loadCache]);

  useEffect(() => {
    if (Platform.OS !== 'android') return;
    const poll = () => {
      setWatchBt(isWatchBluetoothConnected());
      setBg247(isBackgroundServiceRunning());
    };
    poll();
    const id = setInterval(poll, 5000);
    const sub = AppState.addEventListener('change', (s) => {
      if (s === 'active') poll();
    });
    return () => {
      clearInterval(id);
      sub.remove();
    };
  }, []);

  useEffect(() => {
    if (isVoiceActive) {
      pulseScale.value = withRepeat(
        withSequence(
          withTiming(1.06, { duration: 680, easing: Easing.out(Easing.cubic) }),
          withTiming(1.0, { duration: 680, easing: Easing.inOut(Easing.cubic) })
        ),
        -1,
        false
      );
      pulseOpacity.value = withRepeat(
        withSequence(
          withTiming(0.65, { duration: 680 }),
          withTiming(0.18, { duration: 680 })
        ),
        -1,
        false
      );
    } else {
      pulseScale.value = withTiming(1, { duration: 260 });
      pulseOpacity.value = withTiming(0, { duration: 260 });
    }
  }, [isVoiceActive, pulseOpacity, pulseScale]);

  const auraStyle = useAnimatedStyle(() => ({
    transform: [{ scale: pulseScale.value }],
    opacity: pulseOpacity.value,
  }));

  const pttWrapStyle = useAnimatedStyle(() => ({
    transform: [{ scale: pttScale.value }],
  }));

  const haptic = (medium = false) => {
    if (!settings.hapticsEnabled) return;
    try {
      void Haptics.impactAsync(
        medium ? Haptics.ImpactFeedbackStyle.Medium : Haptics.ImpactFeedbackStyle.Light
      );
    } catch {}
  };

  const toggleVoiceMode = () => {
    haptic();
    void settings.update({ voiceRepliesEnabled: !settings.voiceRepliesEnabled });
  };

  const toggleWakeWord = () => {
    haptic();
    const next = !settings.wake_word_enabled;
    void settings.update({ wake_word_enabled: next, handsFreeMode: next });
  };

  const dotColor = isConnected
    ? linkInfo.secure
      ? SakuraColors.online
      : SakuraColors.cyan
    : linkState === 'connecting'
    ? SakuraColors.gold
    : SakuraColors.warn;

  const isReplaced = linkInfo.reason?.includes('заменено') || linkInfo.reason?.includes('сессия');

  return (
    <SafeAreaView style={styles.safeArea} edges={['top']}>
      {/* Парящая стеклянная шапка */}
      <View style={styles.topBar}>
        <Pressable
          style={styles.brandChip}
          onPress={() => {
            haptic();
            router.push('/(tabs)/settings' as any);
          }}>
          <LinearGradient
            pointerEvents="none"
            colors={['rgba(28, 20, 44, 0.88)', 'rgba(13, 9, 22, 0.92)']}
            start={{ x: 0, y: 0 }}
            end={{ x: 1, y: 1 }}
            style={StyleSheet.absoluteFill}
          />
          <SakuraLogo size={17} />
          <Text style={styles.brandText} numberOfLines={1} allowFontScaling={false}>
            SAKURA
          </Text>
          <View style={[styles.statusDot, { backgroundColor: dotColor }]} />
        </Pressable>

        <View style={styles.topActions}>
          <Pressable
            style={({ pressed }) => [
              styles.pillBtn,
              !settings.wake_word_enabled
                ? { borderColor: SakuraColors.lineStrong, backgroundColor: SakuraColors.panel }
                : { borderColor: SakuraColors.cyan + '66', backgroundColor: 'rgba(114,239,255,0.14)' },
              pressed && { opacity: 0.78 },
            ]}
            onPress={toggleWakeWord}>
            <Ear
              size={13}
              color={
                wakeStatus === 'listening'
                  ? SakuraColors.online
                  : settings.wake_word_enabled
                  ? SakuraColors.cyan
                  : SakuraColors.inkDim
              }
            />
            <Text
              numberOfLines={1}
              allowFontScaling={false}
              style={[
                styles.pillBtnText,
                {
                  color: settings.wake_word_enabled ? SakuraColors.cyan : SakuraColors.inkDim,
                },
              ]}>
              {wakeStatus === 'listening' ? 'Сакура' : 'Вейк'}
            </Text>
          </Pressable>

          <Pressable
            style={({ pressed }) => [
              styles.pillBtn,
              !settings.voiceRepliesEnabled && {
                borderColor: SakuraColors.lineStrong,
                backgroundColor: SakuraColors.panel,
              },
              settings.voiceRepliesEnabled && {
                borderColor: accent + '66',
                backgroundColor: accent + '1C',
              },
              pressed && { opacity: 0.78 },
            ]}
            onPress={toggleVoiceMode}>
            {settings.voiceRepliesEnabled ? (
              <Volume2 size={13} color={accent} />
            ) : (
              <VolumeX size={13} color={SakuraColors.inkDim} />
            )}
            <Text
              numberOfLines={1}
              allowFontScaling={false}
              style={[
                styles.pillBtnText,
                { color: settings.voiceRepliesEnabled ? accent : SakuraColors.inkDim },
              ]}>
              {settings.voiceRepliesEnabled ? 'Голос' : 'Текст'}
            </Text>
          </Pressable>
        </View>
      </View>

      {/* Единая воздушная строка статуса экосистемы (VPS · ПК · Часы · 24/7) */}
      <View style={styles.ecoRow}>
        <Pressable
          style={[
            styles.ecoChip,
            isConnected && { borderColor: (linkInfo.secure ? SakuraColors.online : SakuraColors.cyan) + '45' },
          ]}
          onPress={() => {
            haptic();
            router.push('/(tabs)/settings' as any);
          }}>
          <View style={[styles.ecoDot, { backgroundColor: dotColor }]} />
          <Lock size={10.5} color={isConnected ? (linkInfo.secure ? SakuraColors.online : SakuraColors.cyan) : SakuraColors.inkDim} />
          <Text allowFontScaling={false} numberOfLines={1} style={[styles.ecoText, isConnected && { color: SakuraColors.ink }]}>
            {isConnected ? 'VPS' : 'Оффлайн'}
          </Text>
        </Pressable>

        <Pressable
          style={[styles.ecoChip, pcOnline && { borderColor: SakuraColors.cyan + '44' }]}
          onPress={() => {
            haptic();
            router.push('/(tabs)/devices' as any);
          }}>
          <View style={[styles.ecoDot, { backgroundColor: pcOnline ? SakuraColors.cyan : SakuraColors.offline }]} />
          <Monitor size={10.5} color={pcOnline ? SakuraColors.cyan : SakuraColors.inkDim} />
          <Text allowFontScaling={false} numberOfLines={1} style={[styles.ecoText, pcOnline && { color: SakuraColors.ink }]}>
            ПК
          </Text>
        </Pressable>

        {Platform.OS === 'android' && (
          <>
            <Pressable
              style={[styles.ecoChip, watchBt && { borderColor: SakuraColors.accent + '50' }]}
              onPress={() => {
                haptic();
                router.push('/(tabs)/settings' as any);
              }}>
              <View style={[styles.ecoDot, { backgroundColor: watchBt ? SakuraColors.accent : SakuraColors.offline }]} />
              <Watch size={10.5} color={watchBt ? SakuraColors.accent : SakuraColors.inkDim} />
              <Text allowFontScaling={false} numberOfLines={1} style={[styles.ecoText, watchBt && { color: SakuraColors.ink }]}>
                Часы
              </Text>
            </Pressable>

            <Pressable
              style={[styles.ecoChip, bg247 && { borderColor: SakuraColors.online + '44' }]}
              onPress={() => {
                haptic();
                router.push('/(tabs)/settings' as any);
              }}>
              <View style={[styles.ecoDot, { backgroundColor: bg247 ? SakuraColors.online : SakuraColors.warn }]} />
              <ShieldCheck size={10.5} color={bg247 ? SakuraColors.online : SakuraColors.warn} />
              <Text allowFontScaling={false} numberOfLines={1} style={[styles.ecoText, TABULAR_NUMS, bg247 && { color: SakuraColors.ink }]}>
                24/7
              </Text>
            </Pressable>
          </>
        )}
      </View>

      {/* Баннер статуса связи */}
      {!isConnected && (
        <Pressable
          style={({ pressed }) => [
            styles.banner,
            needsPairing ? styles.bannerPairing : styles.bannerWarn,
            pressed && { opacity: 0.85 },
          ]}
          onPress={() => {
            haptic();
            if (isReplaced) {
              void connect(serverUrl, token);
            } else {
              router.push('/(tabs)/settings' as any);
            }
          }}>
          {needsPairing ? (
            <KeyRound size={14} color={accent} />
          ) : (
            <WifiOff size={14} color={SakuraColors.warn} />
          )}
          <Text
            style={[
              styles.bannerText,
              { color: needsPairing ? SakuraColors.ink : SakuraColors.warn },
            ]}
            numberOfLines={1}>
            {needsPairing
              ? 'Нужно спаривание (/pair в Telegram) →'
              : isReplaced
              ? 'Сессия заменена · Нажми чтобы вернуть связь'
              : linkInfo.reason || 'Нет связи · Настройки →'}
          </Text>
        </Pressable>
      )}

      {/* Сцена Ядра */}
      <View style={styles.coreStage}>
        <View style={styles.orbCenter}>
          <SakuraCore state={visualState} audioLevel={activeAudioLevel} size={268} />
          <View style={styles.coreMeta}>
            <Text style={[styles.orbKana, { color: stateTheme.color }]}>{stateTheme.kana}</Text>
            <Text style={styles.orbTitle}>
              {isRecording ? 'Слушаю тебя…' : stateTheme.label}
            </Text>
            <Text style={styles.orbQuote} numberOfLines={2}>
              {micError
                ? micError
                : isConnected
                ? wakeStatus === 'listening'
                  ? 'Скажи «Сакура», чтобы задать вопрос…'
                  : status?.quote || status?.context || stateTheme.hudStatus
                : needsPairing
                ? 'Спарь телефон во вкладке Настройки'
                : 'Подключаюсь к серверу Сакуры…'}
            </Text>
          </View>
        </View>

        <View style={styles.bottomZone}>
          {lastReply ? (
            <Pressable
              onPress={() => {
                haptic();
                router.push('/(tabs)/chat' as any);
              }}>
              <GlassCard style={styles.replyPreviewCard} accent="pink">
                <View style={[styles.replyLeftBar, { backgroundColor: accent }]} />
                <View style={styles.replyHeader}>
                  <Text style={[styles.replyBadge, { color: accent }]}>Последний ответ</Text>
                  <Text style={styles.replyLink}>В чат →</Text>
                </View>
                <Text style={styles.replyPreviewText} numberOfLines={3}>
                  {lastReply}
                </Text>
              </GlassCard>
            </Pressable>
          ) : null}

          <View style={styles.pttContainer}>
            <Animated.View
              pointerEvents="none"
              style={[
                styles.pttAura,
                {
                  borderColor: isRecording ? SakuraColors.cyan : stateTheme.color,
                  backgroundColor: isRecording
                    ? 'rgba(114, 239, 255, 0.14)'
                    : stateTheme.glow,
                },
                auraStyle,
              ]}
            />
            <Animated.View style={pttWrapStyle}>
              <Pressable
                onPressIn={() => {
                  pttScale.set(withSpring(0.965, { damping: 16, stiffness: 320 }));
                  haptic(true);
                  void startRecording();
                }}
                onPressOut={() => {
                  pttScale.set(withSpring(1, { damping: 15, stiffness: 260 }));
                  void stopAndSend();
                }}
                disabled={!isConnected || isSending}
                style={[
                  styles.pttOuter,
                  {
                    borderColor: isRecording ? SakuraColors.cyan + 'AA' : accent + '66',
                    opacity: !isConnected ? 0.48 : 1,
                  },
                ]}>
                <LinearGradient
                  pointerEvents="none"
                  colors={
                    isRecording
                      ? ['rgba(255, 92, 184, 0.28)', 'rgba(114, 239, 255, 0.22)', 'rgba(15, 11, 26, 0.92)']
                      : ['rgba(32, 22, 52, 0.92)', 'rgba(18, 12, 30, 0.96)', 'rgba(10, 7, 18, 0.98)']
                  }
                  start={{ x: 0, y: 0 }}
                  end={{ x: 1, y: 1 }}
                  style={StyleSheet.absoluteFill}
                />
                <LinearGradient
                  pointerEvents="none"
                  colors={['rgba(255,255,255,0)', 'rgba(255,244,250,0.22)', 'rgba(255,255,255,0)']}
                  start={{ x: 0, y: 0 }}
                  end={{ x: 1, y: 0 }}
                  style={styles.pttSpecular}
                />
                <View
                  style={[
                    styles.pttIconWrap,
                    {
                      backgroundColor: isRecording ? SakuraColors.cyan : accent + '26',
                      borderColor: isRecording ? SakuraColors.cyan : accent + '66',
                    },
                  ]}>
                  <Mic size={20} color={isRecording ? '#07050C' : accent} />
                </View>
                <Text
                  style={styles.pttText}
                  numberOfLines={1}
                  allowFontScaling={false}
                  adjustsFontSizeToFit
                  minimumFontScale={0.86}>
                  {isRecording
                    ? 'Говори… отпусти для отправки'
                    : isSending
                    ? 'Сакура думает…'
                    : 'Удерживай, чтобы сказать'}
                </Text>
              </Pressable>
            </Animated.View>
          </View>
        </View>
      </View>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safeArea: {
    flex: 1,
    backgroundColor: 'transparent',
  },
  topBar: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    paddingHorizontal: 14,
    paddingTop: 10,
    paddingBottom: 6,
  },
  topActions: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
    flexShrink: 0,
  },
  brandChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 7,
    paddingHorizontal: 12,
    paddingVertical: 7.5,
    borderRadius: 999,
    borderWidth: 1,
    borderColor: SakuraColors.lineStrong,
    overflow: 'hidden',
    flexShrink: 0,
  },
  brandText: {
    fontFamily: SakuraFonts.display,
    flexShrink: 0,
    fontSize: 12,
    lineHeight: 15,
    color: SakuraColors.ink,
    letterSpacing: 1.0,
    includeFontPadding: false,
  },
  statusDot: {
    width: 7,
    height: 7,
    borderRadius: 3.5,
    flexShrink: 0,
  },
  pillBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 5,
    paddingHorizontal: 11,
    paddingVertical: 7.5,
    borderRadius: 999,
    borderWidth: 1,
    borderTopColor: SakuraColors.glassHighlight,
    flexShrink: 0,
  },
  pillBtnText: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 11.5,
    includeFontPadding: false,
  },
  ecoRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 7,
    paddingHorizontal: 14,
    paddingTop: 2,
    paddingBottom: 2,
  },
  ecoChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4.5,
    paddingHorizontal: 10,
    paddingVertical: 4.5,
    borderRadius: 999,
    backgroundColor: 'rgba(18, 13, 29, 0.78)',
    borderWidth: 1,
    borderColor: SakuraColors.line,
  },
  ecoDot: {
    width: 5,
    height: 5,
    borderRadius: 2.5,
  },
  ecoText: {
    fontFamily: SakuraFonts.sansSemi,
    fontSize: 10.5,
    color: SakuraColors.inkDim,
    includeFontPadding: false,
  },
  banner: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    marginHorizontal: 14,
    marginTop: 6,
    paddingHorizontal: 13,
    paddingVertical: 9,
    borderRadius: 14,
    borderWidth: 1,
  },
  bannerPairing: {
    backgroundColor: SakuraColors.accentSoft,
    borderColor: SakuraColors.borderAccent,
  },
  bannerWarn: {
    backgroundColor: SakuraColors.warnSoft,
    borderColor: 'rgba(255, 184, 77, 0.38)',
  },
  bannerText: {
    fontFamily: SakuraFonts.sansSemi,
    flex: 1,
    fontSize: 12,
  },
  coreStage: {
    flex: 1,
    justifyContent: 'space-between',
    paddingHorizontal: 14,
    paddingTop: 2,
    paddingBottom: 14,
  },
  orbCenter: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
  },
  coreMeta: {
    alignItems: 'center',
    gap: 5,
    marginTop: -8,
  },
  orbKana: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 12,
    letterSpacing: 4,
  },
  orbTitle: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 25,
    color: SakuraColors.ink,
    letterSpacing: -0.4,
  },
  orbQuote: {
    fontFamily: SakuraFonts.sans,
    fontSize: 13,
    color: SakuraColors.inkDim,
    textAlign: 'center',
    maxWidth: '86%',
    lineHeight: 19,
  },
  bottomZone: {
    gap: 12,
  },
  replyPreviewCard: {
    gap: 5,
    paddingVertical: 12,
    paddingLeft: 18,
    paddingRight: 15,
  },
  replyLeftBar: {
    position: 'absolute',
    left: 0,
    top: 16,
    bottom: 16,
    width: 2.5,
    borderRadius: 2,
  },
  replyHeader: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
  },
  replyBadge: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 10.5,
    textTransform: 'uppercase',
    letterSpacing: 1.1,
  },
  replyLink: {
    fontFamily: SakuraFonts.sansSemi,
    fontSize: 11.5,
    color: SakuraColors.inkDim,
  },
  replyPreviewText: {
    fontFamily: SakuraFonts.sans,
    fontSize: 14,
    lineHeight: 20,
    color: SakuraColors.ink,
  },
  pttContainer: {
    position: 'relative',
  },
  pttAura: {
    position: 'absolute',
    top: -4,
    bottom: -4,
    left: -4,
    right: -4,
    borderRadius: 28,
    borderWidth: 1.5,
  },
  pttOuter: {
    position: 'relative',
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 11,
    paddingVertical: 12,
    paddingHorizontal: 16,
    borderRadius: 24,
    borderWidth: 1.2,
    overflow: 'hidden',
  },
  pttSpecular: {
    position: 'absolute',
    top: 0,
    left: 22,
    right: 22,
    height: 1,
  },
  pttIconWrap: {
    width: 36,
    height: 36,
    borderRadius: 18,
    borderWidth: 1,
    alignItems: 'center',
    justifyContent: 'center',
    flexShrink: 0,
  },
  pttText: {
    fontFamily: SakuraFonts.sansBold,
    fontSize: 14,
    color: SakuraColors.ink,
    flexShrink: 1,
    includeFontPadding: false,
  },
});
