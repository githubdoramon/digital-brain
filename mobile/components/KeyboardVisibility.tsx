import React from 'react';
import { AppState, Keyboard, Platform } from 'react-native';

type KeyboardVisibility = {
  visible: boolean;
  reset: () => void;
};

const KeyboardVisibilityContext = React.createContext<KeyboardVisibility>({
  visible: false,
  reset: () => {},
});

export function KeyboardVisibilityProvider({ children }: React.PropsWithChildren) {
  const [visible, setVisible] = React.useState(() => Keyboard.isVisible());

  React.useEffect(() => {
    const show = Keyboard.addListener(
      Platform.OS === 'ios' ? 'keyboardWillShow' : 'keyboardDidShow',
      () => setVisible(true),
    );
    const hide = Keyboard.addListener(
      Platform.OS === 'ios' ? 'keyboardWillHide' : 'keyboardDidHide',
      () => setVisible(false),
    );
    const appState = AppState.addEventListener('change', (state) => {
      if (state === 'active') setVisible(Keyboard.isVisible());
    });
    return () => {
      show.remove();
      hide.remove();
      appState.remove();
    };
  }, []);

  const reset = React.useCallback(() => setVisible(false), []);
  const value = React.useMemo(() => ({ visible, reset }), [visible, reset]);
  return (
    <KeyboardVisibilityContext.Provider value={value}>
      {children}
    </KeyboardVisibilityContext.Provider>
  );
}

export function useKeyboardVisibility() {
  return React.useContext(KeyboardVisibilityContext);
}
