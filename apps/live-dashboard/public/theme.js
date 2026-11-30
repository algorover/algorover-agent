// Applies the saved color theme before the first paint so a light-theme user never sees a dark flash.
// The key and values are owned by src/app/theme.ts (applySavedTheme repeats this at startup); anything
// else means the default dark theme.
try {
	document.documentElement.dataset.theme = localStorage.getItem("algorover.theme") === "light" ? "light" : "dark"
} catch {
	document.documentElement.dataset.theme = "dark"
}
