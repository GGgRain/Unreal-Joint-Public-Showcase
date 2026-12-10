//Copyright 2022~2024 DevGrain. All Rights Reserved.

using System.IO;
using System.Reflection;
using UnrealBuildTool;

public class JointDSL : ModuleRules
{
	public JointDSL(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(new string[]
		{
			"Core",
			"CoreUObject",
			"Engine",
			"Joint",
			"JointEditor",
		});

		PrivateDependencyModuleNames.AddRange(new string[]
		{
			"AIGraph",
			"DesktopPlatform",
			"GameplayTags",
			"InputCore",
			"Json",
			"MainFrame",
			"Projects",
			"PythonScriptPlugin",
			"Slate",
			"SlateCore",
			"SourceCodeAccess",
			"UnrealEd",
		});

		//The generated code includes the headers of JointEditor relative to this folder.
		PublicIncludePaths.Add(Path.Combine(GetJointEditorDirectory(), "Public", "Editor"));
	}

	/// The folder of the JointEditor module. UE 5.1 and later have GetModuleDirectory; UE 5.0 doesn't, so there the
	/// Joint plugin is looked for next to this one, then in the engine's plugins.
	private string GetJointEditorDirectory()
	{
		MethodInfo Method = typeof(ModuleRules).GetMethod("GetModuleDirectory", new[] { typeof(string) });
		if (Method != null) return (string)Method.Invoke(this, new object[] { "JointEditor" });

		string[] Candidates =
		{
			Path.Combine(PluginDirectory, "..", "Joint", "Source", "JointEditor"),
			Path.Combine(EngineDirectory, "Plugins", "Marketplace", "Joint", "Source", "JointEditor"),
			Path.Combine(EngineDirectory, "Plugins", "Joint", "Source", "JointEditor"),
		};

		foreach (string Candidate in Candidates)
		{
			if (Directory.Exists(Candidate)) return Path.GetFullPath(Candidate);
		}

		throw new BuildException("JointDSL: the Joint plugin (Source/JointEditor) was not found next to JointDSL or in the engine's plugins.");
	}
}
