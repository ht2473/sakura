import { WebView, type DomWebViewRef } from '@expo/dom-webview';
import { Asset } from 'expo-asset';
import { useFocusEffect } from 'expo-router';
import React, { memo, useCallback, useEffect, useRef, useState } from 'react';
import { AppState, StyleSheet, Text, View } from 'react-native';
import Animated, { useAnimatedStyle, useSharedValue, withTiming } from 'react-native-reanimated';
import type { SakuraState } from '../../api/types';
import orbHtml from '../../../assets/sakura_orb_reference.html';
import { SakuraColors } from '../../constants/colors';

export type CoreVisualState = SakuraState | 'offline';

interface SakuraCoreProps {
  state: CoreVisualState;
  audioLevel?: number;
  size?: number;
}

interface VisualUpdate {
  state: CoreVisualState;
  audioLevel: number;
}

const MAX_RENDER_RECOVERIES = 4;

const SakuraCoreBase: React.FC<SakuraCoreProps> = ({ state, audioLevel = 0, size = 128 }) => {
  const [isFocused, setIsFocused] = useState(true);
  const [appActive, setAppActive] = useState(AppState.currentState === 'active');
  const [htmlUri, setHtmlUri] = useState<string | null>(null);
  const [assetError, setAssetError] = useState<string | null>(null);
  const [webViewKey, setWebViewKey] = useState(0);

  const webViewRef = useRef<DomWebViewRef>(null);
  const webViewReady = useRef(false);
  const recoveryCount = useRef(0);
  const latestUpdate = useRef<VisualUpdate>({ state, audioLevel });
  const orbOpacity = useSharedValue(0);

  useFocusEffect(
    useCallback(() => {
      setIsFocused(true);
      return () => setIsFocused(false);
    }, [])
  );

  useEffect(() => {
    const subscription = AppState.addEventListener('change', (nextState) => {
      setAppActive(nextState === 'active');
    });
    return () => subscription.remove();
  }, []);

  useEffect(() => {
    let cancelled = false;
    const asset = Asset.fromModule(orbHtml);
    void asset
      .downloadAsync()
      .then(() => {
        if (!asset.localUri) throw new Error('The embedded Sakura HTML asset has no local URI');
        if (!cancelled) setHtmlUri(`${asset.localUri}?embed=1`);
      })
      .catch((error: unknown) => {
        console.error('[SakuraCore] Failed to load the embedded orb renderer', error);
        if (!cancelled) setAssetError(error instanceof Error ? error.message : String(error));
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const sendVisualUpdate = useCallback((update: VisualUpdate) => {
    const level =
      Number.isFinite(update.audioLevel) && update.audioLevel > 0.001
        ? Math.max(0, Math.min(1, update.audioLevel))
        : null;
    webViewRef.current?.injectJavaScript(
      `window.setSakuraState&&window.setSakuraState(${JSON.stringify(update.state)},${level === null ? 'null' : level.toFixed(3)});true;`
    );
  }, []);

  const sendPaused = useCallback((paused: boolean) => {
    webViewRef.current?.injectJavaScript(
      `window.setSakuraPaused&&window.setSakuraPaused(${paused ? 'true' : 'false'});true;`
    );
  }, []);

  const active = isFocused && appActive;

  const handleMessage = useCallback(
    (event: { nativeEvent: { data: string } }) => {
      if (event.nativeEvent.data !== 'sakura-ready') return;
      webViewReady.current = true;
      recoveryCount.current = 0;
      sendVisualUpdate(latestUpdate.current);
      sendPaused(!active);
      orbOpacity.set(withTiming(1, { duration: 280 }));
    },
    [active, orbOpacity, sendPaused, sendVisualUpdate]
  );

  // Pause/resume rAF smoothly without destroying WebView (eliminates tab-switch lag & flashes)
  useEffect(() => {
    if (webViewReady.current) {
      sendPaused(!active);
      if (active) {
        sendVisualUpdate(latestUpdate.current);
      }
    }
  }, [active, sendPaused, sendVisualUpdate]);

  useEffect(() => {
    latestUpdate.current = { state, audioLevel };
    if (active && webViewReady.current) {
      sendVisualUpdate({ state, audioLevel });
    }
  }, [active, audioLevel, sendVisualUpdate, state]);

  const animatedOrbStyle = useAnimatedStyle(() => ({
    opacity: orbOpacity.value,
  }));

  if (assetError) {
    return (
      <View style={[styles.error, { width: size, height: size }]}>
        <Text style={styles.errorText}>Не удалось загрузить орб</Text>
      </View>
    );
  }

  return (
    <View style={[styles.wrap, { width: size, height: size }]} pointerEvents="none">
      {htmlUri ? (
        <Animated.View style={[styles.webViewFill, animatedOrbStyle]}>
          <WebView
            key={webViewKey}
            ref={webViewRef}
            source={{ uri: htmlUri }}
            style={styles.webView}
            containerStyle={styles.webViewContainer}
            onMessage={handleMessage}
            onRenderProcessGone={({ nativeEvent }) => {
              console.warn(
                `[SakuraCore] Embedded renderer ${nativeEvent.didCrash ? 'crashed' : 'terminated'} — recovering`
              );
              webViewReady.current = false;
              orbOpacity.set(0);
              if (recoveryCount.current < MAX_RENDER_RECOVERIES) {
                recoveryCount.current += 1;
                setWebViewKey((k) => k + 1);
              } else {
                setAssetError('Рендер Орба перезапущен слишком много раз');
              }
            }}
            scrollEnabled={false}
            showsHorizontalScrollIndicator={false}
            showsVerticalScrollIndicator={false}
            originWhitelist={['file://*']}
          />
        </Animated.View>
      ) : null}
    </View>
  );
};

export const SakuraCore = memo(SakuraCoreBase);

const styles = StyleSheet.create({
  wrap: {
    alignItems: 'center',
    justifyContent: 'center',
    overflow: 'visible',
    backgroundColor: 'transparent',
  },
  webViewFill: {
    width: '100%',
    height: '100%',
    backgroundColor: 'transparent',
  },
  webViewContainer: {
    width: '100%',
    height: '100%',
    backgroundColor: 'transparent',
  },
  webView: {
    width: '100%',
    height: '100%',
    backgroundColor: 'transparent',
  },
  error: {
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: 'transparent',
  },
  errorText: {
    color: SakuraColors.inkDim,
    fontSize: 11,
    textAlign: 'center',
  },
});
