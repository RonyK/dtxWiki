import { defaultStyles } from "react-json-view-lite";

/**
 * react-json-view-lite's layout with the app's theme colours: each element
 * keeps the package's light class for its spacing and adds a .json-view class
 * (01-base.css) whose colour is a theme token.
 */
export const jsonViewStyles = {
  ...defaultStyles,
  container: `${defaultStyles.container} json-view`,
  label: `${defaultStyles.label} json-view__label`,
  clickableLabel: `${defaultStyles.clickableLabel} json-view__label`,
  nullValue: `${defaultStyles.nullValue} json-view__null`,
  undefinedValue: `${defaultStyles.undefinedValue} json-view__null`,
  stringValue: `${defaultStyles.stringValue} json-view__string`,
  booleanValue: `${defaultStyles.booleanValue} json-view__boolean`,
  numberValue: `${defaultStyles.numberValue} json-view__number`,
  otherValue: `${defaultStyles.otherValue} json-view__other`,
  punctuation: `${defaultStyles.punctuation} json-view__punctuation`,
  collapseIcon: `${defaultStyles.collapseIcon} json-view__punctuation`,
  expandIcon: `${defaultStyles.expandIcon} json-view__punctuation`,
  collapsedContent: `${defaultStyles.collapsedContent} json-view__punctuation`,
};
