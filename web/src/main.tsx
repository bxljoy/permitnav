import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import PrivacyPage from "./Privacy";
import "./styles.css";

// The privacy notice is a page of its own, open to everyone: nothing of the app runs for it.
const notice = window.location.pathname === "/privacy";
createRoot(document.getElementById("root")!).render(<StrictMode>{notice ? <PrivacyPage /> : <App />}</StrictMode>);
