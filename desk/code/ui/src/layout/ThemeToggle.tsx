import { useThemeStore, type ThemeMode } from "../store/themeStore";
import styles from "./ThemeToggle.module.css";

const OPTIONS: { mode: ThemeMode; label: string }[] = [
  { mode: "system", label: "Auto" },
  { mode: "dark", label: "Dark" },
  { mode: "light", label: "Light" },
];

export function ThemeToggle(): JSX.Element {
  const mode = useThemeStore((s) => s.mode);
  const setMode = useThemeStore((s) => s.setMode);
  return (
    <div className={styles.segmented} role="group" aria-label="Colour theme">
      {OPTIONS.map((option) => (
        <button
          key={option.mode}
          type="button"
          className={option.mode === mode ? `${styles.option} ${styles.active}` : styles.option}
          aria-pressed={option.mode === mode}
          onClick={() => setMode(option.mode)}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
