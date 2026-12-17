/**
 * LiveEqualizer — живой 3-полосный эквалайзер активного трека на Reanimated 4
 * (аналог десктопного .eq-bar из desktop/ui/src/index.css).
 */

import React, { memo, useEffect } from 'react';
import { StyleSheet, View } from 'react-native';
import Animated, {
  Easing,
  useAnimatedStyle,
  useSharedValue,
  withDelay,
  withRepeat,
  withSequence,
  withTiming,
} from 'react-native-reanimated';

interface LiveEqualizerProps {
  active: boolean;
  color: string;
  height?: number;
}

const EqBar: React.FC<{
  active: boolean;
  color: string;
  maxH: number;
  delayMs: number;
  durationMs: number;
}> = memo(function EqBar({ active, color, maxH, delayMs, durationMs }) {
  const scale = useSharedValue(0.32);

  useEffect(() => {
    if (active) {
      scale.value = withDelay(
        delayMs,
        withRepeat(
          withSequence(
            withTiming(1, { duration: durationMs, easing: Easing.inOut(Easing.ease) }),
            withTiming(0.26, { duration: durationMs, easing: Easing.inOut(Easing.ease) })
          ),
          -1,
          false
        )
      );
    } else {
      scale.value = withTiming(0.32, { duration: 200 });
    }
  }, [active, delayMs, durationMs, scale]);

  const animStyle = useAnimatedStyle(() => ({
    height: Math.max(3, maxH * scale.value),
  }));

  return <Animated.View style={[styles.bar, { backgroundColor: color }, animStyle]} />;
});

const LiveEqualizerBase: React.FC<LiveEqualizerProps> = ({ active, color, height = 14 }) => (
  <View style={[styles.row, { height }]}>
    <EqBar active={active} color={color} maxH={height} delayMs={0} durationMs={380} />
    <EqBar active={active} color={color} maxH={height} delayMs={140} durationMs={460} />
    <EqBar active={active} color={color} maxH={height} delayMs={260} durationMs={340} />
  </View>
);

export const LiveEqualizer = memo(LiveEqualizerBase);

const styles = StyleSheet.create({
  row: {
    flexDirection: 'row',
    alignItems: 'flex-end',
    gap: 2.5,
  },
  bar: {
    width: 2.8,
    borderRadius: 2,
  },
});
