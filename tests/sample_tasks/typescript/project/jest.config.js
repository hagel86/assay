/** @type {import('jest').Config} */
module.exports = {
  testEnvironment: "node",
  clearMocks: true,
  transform: {
    "^.+\\.ts$": ["ts-jest", { tsconfig: "tsconfig.json" }],
  },
  reporters: [
    "default",
    [
      "jest-junit",
      {
        classNameTemplate: "{filepath}",
        titleTemplate: "{title}",
        outputDirectory: "/tmp",
        outputName: "junit.xml",
        addEmptySuite: false,
      },
    ],
  ],
};
