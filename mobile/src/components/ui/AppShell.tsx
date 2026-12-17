/**
 * AppShell — живой обсидиановый фон «Liquid Obsidian & Neural Sakura» на всех экранах.
 *
 * Плавная state-аврора на Reanimated 4 синхронизирована с текущим состоянием Сакуры
 * (idle / listening / thinking / speaking / offline) 1-в-1 с десктопом Sakura v1.0.0.
 */

import { LinearGradient } from 'expo-linear-gradient';
import React, { memo, useEffect, useSyncExternalStore } from 'react';
import { Platform, StyleSheet, useWindowDimensions, View } from 'react-native';
import Animated, {
  Easing,
  useAnimatedStyle,
  useSharedValue,
  withRepeat,
  withSequence,
  withTiming,
} from 'react-native-reanimated';
import Svg, { Circle, Defs, RadialGradient, Stop } from 'react-native-svg';
import { CORE_STATE_STYLE, SakuraColors } from '../../constants/colors';
import { useVoiceRecorderStore } from '../../hooks/useVoiceRecorder';
import { useChatStore } from '../../stores/useChatStore';
import { useConnectionStore } from '../../stores/useConnectionStore';
import type { CoreVisualState } from '../core/SakuraCore';

const emptySubscribe = () => () => {};

function useIsHydrated() {
  return useSyncExternalStore(
    emptySubscribe,
    () => true,
    () => false
  );
}

const AURORA_STATES: CoreVisualState[] = ['idle', 'listening', 'thinking', 'speaking', 'offline'];

const StateAuroraLayer: React.FC<{
  stateKey: CoreVisualState;
  active: boolean;
}> = memo(function StateAuroraLayer({ stateKey, active }) {
  const theme = CORE_STATE_STYLE[stateKey];
  const opacity = useSharedValue(active ? 1 : 0);

  useEffect(() => {
    opacity.value = withTiming(active ? 1 : 0, {
      duration: 650,
      easing: Easing.out(Easing.cubic),
    });
  }, [active, opacity]);

  const animatedStyle = useAnimatedStyle(() => ({
    opacity: opacity.value,
  }));

  return (
    <Animated.View pointerEvents="none" style={[StyleSheet.absoluteFill, animatedStyle]}>
      <Svg width="100%" height="100%" preserveAspectRatio="none" viewBox="0 0 400 840">
        <Defs>
          <RadialGradient id={`top_${stateKey}`} cx="200" cy="110" r="285" gradientUnits="userSpaceOnUse">
            <Stop offset="0" stopColor={theme.color} stopOpacity={stateKey === 'offline' ? '0.09' : '0.24'} />
            <Stop offset="0.48" stopColor={theme.deep} stopOpacity={stateKey === 'offline' ? '0.06' : '0.16'} />
            <Stop offset="1" stopColor="#07050C" stopOpacity="0" />
          </RadialGradient>
          <RadialGradient id={`bot_${stateKey}`} cx="330" cy="720" r="260" gradientUnits="userSpaceOnUse">
            <Stop offset="0" stopColor={stateKey === 'thinking' ? '#C584FF' : stateKey === 'listening' ? '#72EFFF' : '#C584FF'} stopOpacity={stateKey === 'offline' ? '0.05' : '0.16'} />
            <Stop offset="0.55" stopColor={theme.deep} stopOpacity={stateKey === 'offline' ? '0.04' : '0.10'} />
            <Stop offset="1" stopColor="#07050C" stopOpacity="0" />
          </RadialGradient>
          <RadialGradient id={`mid_${stateKey}`} cx="70" cy="430" r="210" gradientUnits="userSpaceOnUse">
            <Stop offset="0" stopColor={theme.color} stopOpacity={stateKey === 'offline' ? '0.03' : '0.09'} />
            <Stop offset="1" stopColor="#07050C" stopOpacity="0" />
          </RadialGradient>
        </Defs>
        <Circle cx="200" cy="110" r="285" fill={`url(#top_${stateKey})`} />
        <Circle cx="70" cy="430" r="210" fill={`url(#mid_${stateKey})`} />
        <Circle cx="330" cy="720" r="260" fill={`url(#bot_${stateKey})`} />
      </Svg>
    </Animated.View>
  );
});

const AmbientBackdrop: React.FC<{ visualState: CoreVisualState }> = memo(function AmbientBackdrop({ visualState }) {
  const breathe = useSharedValue(1);

  useEffect(() => {
    breathe.value = withRepeat(
      withSequence(
        withTiming(1.06, { duration: 4200, easing: Easing.inOut(Easing.sin) }),
        withTiming(0.98, { duration: 4200, easing: Easing.inOut(Easing.sin) })
      ),
      -1,
      true
    );
  }, [breathe]);

  const breatheStyle = useAnimatedStyle(() => ({
    transform: [{ scale: breathe.value }],
  }));

  return (
    <View pointerEvents="none" style={StyleSheet.absoluteFill}>
      <LinearGradient
        colors={['#0B0714', '#07050C', '#040208']}
        locations={[0, 0.52, 1]}
        start={{ x: 0.5, y: 0 }}
        end={{ x: 0.5, y: 1 }}
        style={StyleSheet.absoluteFill}
      />
      <Animated.View pointerEvents="none" style={[StyleSheet.absoluteFill, breatheStyle]}>
        {AURORA_STATES.map((st) => (
          <StateAuroraLayer key={st} stateKey={st} active={visualState === st} />
        ))}
      </Animated.View>
    </View>
  );
});

export const AppShell: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { width } = useWindowDimensions();
  const hydrated = useIsHydrated();
  const linkState = useConnectionStore((s) => s.linkState);
  const sakuraState = useChatStore((s) => s.sakuraState);
  const isRecording = useVoiceRecorderStore((s) => s.isRecording);

  const visualState: CoreVisualState =
    linkState === 'connected' ? (isRecording ? 'listening' : sakuraState) : 'offline';

  const isWide = (Platform.OS !== 'web' || hydrated) && width > 540;

  if (!isWide) {
    return (
      <View style={styles.mobileFull}>
        <AmbientBackdrop visualState={visualState} />
        {children}
      </View>
    );
  }

  return (
    <View style={styles.desktopBackdrop}>
      <View style={styles.ambientGlowTop} />
      <View style={styles.ambientGlowBottom} />
      <View style={styles.phoneFrame}>
        <AmbientBackdrop visualState={visualState} />
        {children}
      </View>
    </View>
  );
};

const styles = StyleSheet.create({
  mobileFull: {
    flex: 1,
    backgroundColor: SakuraColors.bg,
  },
  desktopBackdrop: {
    flex: 1,
    backgroundColor: '#040207',
    alignItems: 'center',
    justifyContent: 'center',
    overflow: 'hidden',
  },
  ambientGlowTop: {
    position: 'absolute',
    top: -140,
    width: 520,
    height: 360,
    borderRadius: 260,
    backgroundColor: 'rgba(255, 100, 164, 0.08)',
  },
  ambientGlowBottom: {
    position: 'absolute',
    bottom: -160,
    width: 480,
    height: 340,
    borderRadius: 240,
    backgroundColor: 'rgba(110, 26, 158, 0.16)',
  },
  phoneFrame: {
    flex: 1,
    width: '100%',
    maxWidth: 450,
    maxHeight: 920,
    backgroundColor: SakuraColors.bg,
    borderLeftWidth: 1,
    borderRightWidth: 1,
    borderColor: SakuraColors.lineStrong,
    shadowColor: '#000',
    shadowOffset: { width: 0, height: 18 },
    shadowOpacity: 0.65,
    shadowRadius: 36,
    overflow: 'hidden',
  },
});
