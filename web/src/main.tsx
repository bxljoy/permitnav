import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import AccountPage from "./Account";
import PrivacyPage from "./Privacy";
import "./styles.css";

// The privacy notice is a page of its own, open to everyone: nothing of the app runs for it.
// So is a person's own account (a copy of their data, deleting it), for whoever is signed in.
const path = window.location.pathname;
const page = path === "/privacy" ? <PrivacyPage /> : path === "/account" ? <AccountPage /> : <App />;
createRoot(document.getElementById("root")!).render(<StrictMode>{page}</StrictMode>);
