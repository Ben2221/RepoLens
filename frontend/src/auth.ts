import { useSyncExternalStore } from "react";
import { getSession, subscribeSession } from "./api/client";

export const useSession = () => useSyncExternalStore(subscribeSession, getSession);
