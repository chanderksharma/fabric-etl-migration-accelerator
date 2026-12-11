import { createContext, useContext } from "react";

export interface BusinessFilterContextValue {
  businessDomain: string;
  businessOwner: string;
  domains: string[];
  owners: string[];
  setBusinessDomain: (value: string) => void;
  setBusinessOwner: (value: string) => void;
}

const defaultValue: BusinessFilterContextValue = {
  businessDomain: "",
  businessOwner: "",
  domains: [],
  owners: [],
  setBusinessDomain: () => undefined,
  setBusinessOwner: () => undefined,
};

export const BusinessFilterContext =
  createContext<BusinessFilterContextValue>(defaultValue);

export function useBusinessFilterContext(): BusinessFilterContextValue {
  return useContext(BusinessFilterContext);
}
