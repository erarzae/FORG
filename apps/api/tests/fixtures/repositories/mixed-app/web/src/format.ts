export type Greeting = { name: string; language: string };

export function format(greeting: Greeting): string {
  const word = greeting.language === "de" ? "Hallo" : "Hello";
  return `${word}, ${greeting.name}!`;
}
